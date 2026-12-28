# Bot de futuros BingX con señales a Telegram

Cruce de medias (20/50 por defecto) sobre velas cerradas de 4h, filtrado por la media de 200. Avisa por Telegram y, si lo activas, opera en BingX.

## Antes de poner dinero real

- **Servidor:** BingX restringe EE. UU., Países Bajos y Singapur, y las regiones de Railway están en esos países. La API puede rechazar las peticiones, y operar así puede incumplir sus condiciones.
- **España:** la licencia MiCA de BingX EU no cubre futuros. Comprueba en cnmv.es si puedes operar con esta plataforma.
- **Riesgo:** con apalancamiento puedes perder todo el margen. Las pruebas históricas dan resultados irregulares y no garantizan nada: ejecuta `python backtest.py` antes.

## 1. Telegram
1. Habla con `@BotFather`, envía `/newbot` y copia el token.
2. Escribe un mensaje a tu bot nuevo.
3. Abre `https://api.telegram.org/bot<TOKEN>/getUpdates` y copia el número de `"chat":{"id":...}`.

## 2. GitHub
Crea un repositorio **privado** y sube todos los archivos, también los que empiezan por punto. No subas un `.env` con claves.

## 3. Railway
1. **New Project > Deploy from GitHub repo** y elige el repositorio.
2. En **Variables** añade `TELEGRAM_TOKEN` y `TELEGRAM_CHAT_ID` (suficiente para solo señales).
3. Despliega. Debe llegarte "Bot BingX iniciado" a Telegram.
4. Si no arranca solo: **Settings > Start Command** = `python main.py`. No necesita dominio ni puerto.

## 4. Fases

| Fase | DRY_RUN | SANDBOX |
|---|---|---|
| Solo señales (por defecto) | true | true |
| Demo VST (saldo ficticio) | false | true |
| Dinero real | false | false |

Solo la palabra `false` desactiva la protección.

## 5. Claves de BingX (demo o real)
- Crea la API key con permisos de **lectura** y **trading de futuros perpetuos**. **Nunca actives retiros.**
- En los ajustes de futuros pon el **modo de posición en cobertura (Hedge)**.
- El saldo USDT debe estar en la cuenta de futuros perpetuos.
- Añade `BINGX_API_KEY` y `BINGX_API_SECRET` en Railway.

## Variables

| Variable | Por defecto | Qué es |
|---|---|---|
| SYMBOL | BTC/USDT:USDT | Perpetuo USDT |
| TIMEFRAME | 4h | Temporalidad de las velas |
| FAST_MA / SLOW_MA | 20 / 50 | Medias móviles |
| TREND_MA | 200 | Largos solo por encima de esta media, cortos por debajo; 0 quita el filtro |
| MAX_SIGNALS | 5 | Con SYMBOL=ALL, señales enviadas por vela; 0 = todas |
| MIN_VOLUME_24H | 10000000 | Con SYMBOL=ALL, volumen mínimo de 24 h en USDT |
| LEVERAGE | 5 | Apalancamiento |
| MARGIN_USDT | 20 | Margen por operación (con x5 = 100 USDT de posición) |
| STOP_LOSS_PCT | 3 | Stop en % del precio; 0 lo quita |
| CHECK_INTERVAL | 60 | Segundos entre revisiones |

## Cómo se comporta
- Al arrancar no actúa sobre velas pasadas: espera al siguiente cruce (puede tardar días o semanas).
- Con un cruce cierra la posición contraria. Solo abre la nueva si va a favor de la tendencia, en margen aislado y con stop loss.
- Con SYMBOL=ALL ordena las señales por cercanía a la media de tendencia. Envía entradas, no avisos de salida: decide tu salida (stop o cruce contrario) al entrar.
- Si una orden falla, te avisa y **no la reintenta**: revisa BingX.
- Deja el par solo para el bot: en cada cruce que cambia su posición (o sin posición) cancela las órdenes pendientes de ese par.
