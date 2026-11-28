# Entrega de señales a CryptoPilot AI

CryptoPilot AI recibe las entradas de Onza y las **ejecuta con dinero real** en la cuenta de cada cliente (Bitunix o Binance). Por eso este canal es más estricto que los demás: destino fijo, entradas con vigencia de pocos minutos y sin reenvío de lo acumulado.

Es un proceso aparte (`cryptopilot_worker.py`) con tablas propias (`cryptopilot_*`). Solo **lee** `tv_events`. No modifica el receptor de TradingView, la contabilidad, Telegram ni VORZA, y ninguno de ellos espera su respuesta.

## Qué se envía

| Evento de Onza | Se envía a CryptoPilot | Destino |
|---|---|---|
| `entry` | Sí, como señal nueva | `POST https://trade.cryptopilot-ai.com/api/v1/signals/provider` |
| `close` (señal contraria) | Sí, como cierre de ese símbolo y dirección | `POST .../api/v1/signals/provider/close` |
| `tp1`, `tp2`, `tp3`, `sl` | No | CryptoPilot coloca sus propios TP y SL en el exchange |

### Entrada

```json
{
  "secret": "<CRYPTOPILOT_WEBHOOK_SECRET>",
  "symbol": "ETHUSDT",
  "side": "LONG",
  "entry": 100.0,
  "stop_loss": 98.0,
  "take_profits": [101.0, 102.0, 103.0],
  "leverage": 20,
  "external_id": "ETHUSD.P_1H_1790559000000"
}
```

`symbol` va sin `.P` y en USDT; `external_id` es el `signalId` de Onza. Con él CryptoPilot reconoce un reintento y **no ejecuta la señal dos veces** (responde 200 con `duplicate: true`). El monto, el apalancamiento efectivo y el reparto entre TPs los define cada cliente en su panel de CryptoPilot.

### Cierre

```json
{
  "secret": "<CRYPTOPILOT_WEBHOOK_SECRET>",
  "symbol": "ETHUSDT",
  "action": "close",
  "side": "LONG",
  "external_id": "ETHUSD.P_1H_1790559000000"
}
```

`side` hace que CryptoPilot cierre solo posiciones de esa dirección: un cierre que llegue tarde no toca la posición contraria abierta después.

## Reglas de seguridad

- **Vigencia.** Una entrada que no se confirma en `CRYPTOPILOT_EXPIRES_MINUTES` (3 por defecto) se descarta: no se abre una operación a un precio viejo. Un cierre vence a los `CRYPTOPILOT_CLOSE_EXPIRES_MINUTES` (15).
- **Sin acumulados.** Al activar el canal, el corte queda en el último evento existente. Lo anterior nunca se envía. Pausar y reactivar descarta lo que estuviera esperando.
- **Orden por símbolo.** Un cierre nunca adelanta a la entrada anterior de su mismo símbolo.
- **Cierre solo de lo enviado.** Si la entrada de una señal no llegó a CryptoPilot (vencida, omitida o rechazada), su cierre tampoco se envía.
- **Un símbolo, una señal** (`CRYPTOPILOT_SAME_SYMBOL=first`). CryptoPilot mantiene una sola posición por símbolo y cliente, y varias temporalidades del mismo símbolo pueden dar señal a la vez. Con `first`, mientras una señal enviada siga abierta en el registro de Onza (sin `tp3`, `sl` ni `close`), las entradas de otras temporalidades de ese símbolo no se envían. Con `latest` se envían todas: CryptoPilot ignora la que va en la misma dirección y **gira la posición** si va en la contraria.
- **Secreto.** Se añade al cuerpo en el momento del envío. No se guarda en la base ni aparece en los logs.

## Variables

| Variable | Valor | Notas |
|---|---|---|
| `CRYPTOPILOT_ENABLED` | `false` | Solo `true` habilita el envío. |
| `CRYPTOPILOT_WEBHOOK_SECRET` | — | Debe ser igual al `WEBHOOK_SECRET` del servidor de CryptoPilot. |
| `CRYPTOPILOT_EXPIRES_MINUTES` | `3` | 1 a 30. |
| `CRYPTOPILOT_CLOSE_EXPIRES_MINUTES` | `15` | 1 a 120. |
| `CRYPTOPILOT_SAME_SYMBOL` | `first` | `first` o `latest`. |
| `CRYPTOPILOT_TIMEFRAMES` | `15M,30M,1H,4H` | Temporalidades que se envían. |
| `CRYPTOPILOT_RATE_PER_MINUTE` | `60` | 1 a 100. El servidor admite 2 por segundo. |
| `CRYPTOPILOT_URL` | — | Opcional; solo admite el endpoint de arriba. |

## Puesta en marcha

1. **Railway con servicios separados:** crear el servicio `onza-cryptopilot` desde la misma carpeta, con Start Command `python cryptopilot_worker.py`, sin red pública, y las variables `DATABASE_URL` y `CRYPTOPILOT_*`. **Un solo contenedor (`start.sh`):** el proceso ya arranca solo; basta con definir las variables.
2. Definir `CRYPTOPILOT_WEBHOOK_SECRET` y dejar `CRYPTOPILOT_ENABLED=false`. Desplegar y comprobar en los logs `CRYPTOPILOT DESACTIVADO`.
3. Cambiar a `CRYPTOPILOT_ENABLED=true` y volver a desplegar. Desde ese momento se envían las señales nuevas.
4. Revisar la cola:

```bash
python cryptopilot_worker.py status
```

En los logs, cada intento aparece como `CRYPTOPILOT RESULTADO` y cada evento que no se envía como `CRYPTOPILOT OMITIDO`, con su motivo.

## Estados de una entrega

| Estado | Significado |
|---|---|
| `pending`, `retry`, `sending` | En curso. |
| `delivered` | CryptoPilot la confirmó. `clients` indica cuántos clientes tenían el bot activo. |
| `skipped` | No se envió por una regla (símbolo ocupado, temporalidad, señal ya avanzada, canal pausado). |
| `expired` | Venció antes de confirmarse. |
| `failed` | CryptoPilot la rechazó por datos (HTTP 400/422). No se repite. |
| `unknown` | Se envió y no hubo respuesta antes de vencer. Revisar en el panel de CryptoPilot. |

Sin conexión, errores 5xx, 429 y secreto rechazado (401/403) se repiten con espera creciente hasta que la entrega vence.

## Pruebas

```bash
python -B -m unittest tests.test_cryptopilot
ONZA_TEST_DATABASE_URL=postgresql://... python -B -m unittest tests.test_cryptopilot_postgres
```

La segunda usa tablas temporales y no cambia datos.
