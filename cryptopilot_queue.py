"""Cola durable de CryptoPilot AI: tablas propias, orden por símbolo y reintentos acotados.

No comparte tablas ni cupo con VORZA o Telegram. Solo LEE `tv_events`.
"""
from __future__ import annotations

from datetime import timedelta

from cryptopilot_delivery import adapt_close, adapt_entry

SCHEMA = """
CREATE TABLE IF NOT EXISTS cryptopilot_control (
 id INTEGER PRIMARY KEY CHECK(id=1), enabled BOOLEAN NOT NULL,
 first_event_id BIGINT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 rate_limited_until TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS cryptopilot_deliveries (
 id BIGSERIAL PRIMARY KEY, event_id BIGINT NOT NULL UNIQUE,
 signal_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('entry','close')),
 symbol TEXT NOT NULL, direction TEXT NOT NULL, timeframe TEXT NOT NULL,
 payload JSONB NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 deadline TIMESTAMPTZ NOT NULL, next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, http_status INTEGER, detail TEXT,
 remote_id TEXT, clients INTEGER, duplicate BOOLEAN, remote_status TEXT,
 UNIQUE(signal_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_cryptopilot_ready ON cryptopilot_deliveries(id)
 WHERE state IN ('pending','retry','sending');
CREATE INDEX IF NOT EXISTS idx_cryptopilot_symbol ON cryptopilot_deliveries(symbol, id);
CREATE TABLE IF NOT EXISTS cryptopilot_attempts (
 id BIGSERIAL PRIMARY KEY, delivery_id BIGINT NOT NULL,
 started_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ,
 state TEXT, http_status INTEGER, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_cryptopilot_attempts_started ON cryptopilot_attempts(started_at);
"""
# Candado propio (distinto del de VORZA) para crear tablas y reservar cupo.
ADVISORY_LOCK = 191128200
# Eventos que terminan una señal en el registro de Onza.
TERMINAL_EVENTS = ("tp3", "sl", "close")
# Estados en los que la entrada pudo llegar a CryptoPilot (o aún puede llegar).
LIVE_STATES = ("pending", "retry", "sending", "delivered", "unknown")
BACKOFF = (2, 5, 10, 20, 30)


def _value(row, key, index=0):
    return row[key] if isinstance(row, dict) else row[index]


def install(cur) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
    cur.execute(SCHEMA)


def configure(cur, enabled: bool) -> None:
    """Guarda el interruptor. Al activar, el corte queda en el último evento: nunca se reenvía lo acumulado."""
    cur.execute("SELECT enabled FROM cryptopilot_control WHERE id=1 FOR UPDATE")
    row = cur.fetchone()
    previous = _value(row, "enabled") if row else None
    if enabled and previous is True:
        return
    cur.execute("SELECT COALESCE(MAX(id),0)+1 AS floor FROM tv_events")
    floor = _value(cur.fetchone(), "floor")
    cur.execute("""INSERT INTO cryptopilot_control(id,enabled,first_event_id) VALUES (1,%s,%s)
     ON CONFLICT(id) DO UPDATE SET enabled=EXCLUDED.enabled,
     first_event_id=GREATEST(cryptopilot_control.first_event_id,EXCLUDED.first_event_id),updated_at=now()""",
                (enabled, floor))
    cur.execute("""UPDATE cryptopilot_deliveries SET state='skipped',finished_at=now(),
     detail='Corte de pausa/reactivacion; sin reenvio de acumulados'
     WHERE state IN ('pending','retry','sending')""")


EVENT_SQL = """SELECT e.id,e.signal_id,e.event_type,e.payload,e.received_at FROM tv_events e
 WHERE e.id >= (SELECT first_event_id FROM cryptopilot_control WHERE id=1 AND enabled)
 AND e.event_type IN ('entry','close') AND e.state='applied'
 AND NOT EXISTS(SELECT 1 FROM cryptopilot_deliveries d WHERE d.event_id=e.id)
 ORDER BY e.id LIMIT 100"""

ADVANCED_SQL = """SELECT 1 FROM tv_events WHERE signal_id=%s AND event_type<>'entry' AND state='applied' LIMIT 1"""

# Otra señal del mismo símbolo cuya entrada pudo llegar a CryptoPilot y que Onza aún no da por terminada.
# Solo se usa con CRYPTOPILOT_SAME_SYMBOL=first; por defecto (all) se envían todas las entradas.
OCCUPIED_SQL = """SELECT d.signal_id FROM cryptopilot_deliveries d
 WHERE d.kind='entry' AND d.symbol=%s AND d.signal_id<>%s AND d.state IN %s
 AND NOT EXISTS(SELECT 1 FROM tv_events t WHERE t.signal_id=d.signal_id
                AND t.event_type IN %s AND t.state='applied')
 ORDER BY d.id LIMIT 1"""

PARENT_SQL = """SELECT state FROM cryptopilot_deliveries WHERE signal_id=%s AND kind='entry'"""


def plan(event: dict, config, now, *, advanced: bool, occupied_by: str | None, parent_state: str | None) -> dict:
    """Decide qué se hace con un evento aplicado. Función pura: no consulta ni escribe nada."""
    payload = event["payload"] or {}
    kind = event["event_type"]
    row = {"event_id": event["id"], "signal_id": event["signal_id"], "kind": kind,
           "symbol": "", "direction": str(payload.get("direction", "")).upper(),
           "timeframe": str(payload.get("timeframe", "")).upper(),
           "payload": {"external_id": event["signal_id"]}, "state": "pending", "detail": None}
    minutes = config.expires if kind == "entry" else config.close_expires
    row["deadline"] = event["received_at"] + timedelta(minutes=minutes)
    try:
        row["payload"] = adapt_entry(payload) if kind == "entry" else adapt_close(payload)
        row["symbol"] = row["payload"]["symbol"]
    except (ValueError, KeyError, TypeError):
        row.update(state="failed", detail="Evento incompatible con el contrato de CryptoPilot")
        return row
    if kind == "entry":
        if row["timeframe"] not in config.timeframes:
            row.update(state="skipped", detail="Temporalidad %s no habilitada para CryptoPilot" % row["timeframe"])
        elif advanced:
            row.update(state="skipped", detail="Señal ya avanzada; no se abre como entrada nueva")
        elif config.policy == "first" and occupied_by:
            row.update(state="skipped", detail="Simbolo ocupado por la señal %s" % occupied_by)
        elif row["deadline"] <= now:
            row.update(state="expired", detail="Entrada antigua; no se opera fuera de tiempo")
    else:
        if parent_state not in ("delivered", "unknown"):
            row.update(state="skipped", detail="Su entrada no se envio a CryptoPilot; nada que cerrar")
        elif row["deadline"] <= now:
            row.update(state="expired", detail="Cierre antiguo; no se envia fuera de tiempo")
    return row


def enqueue(cur, config, now, on_skip=None) -> int:
    """Convierte en entregas los eventos `entry` y `close` ya aplicados. Devuelve cuántas creó."""
    from psycopg2.extras import Json
    from onza_contract import InvalidSignal, internal_pair
    created = 0
    cur.execute(EVENT_SQL)
    for event in cur.fetchall():
        advanced, occupied_by, parent_state = False, None, None
        if event["event_type"] == "entry":
            cur.execute(ADVANCED_SQL, (event["signal_id"],))
            advanced = cur.fetchone() is not None
            try:
                symbol = internal_pair((event["payload"] or {}).get("symbol"))
            except (InvalidSignal, AttributeError, TypeError):
                symbol = ""
            if symbol:
                cur.execute(OCCUPIED_SQL, (symbol, event["signal_id"], LIVE_STATES, TERMINAL_EVENTS))
                row = cur.fetchone()
                occupied_by = row["signal_id"] if row else None
        else:
            cur.execute(PARENT_SQL, (event["signal_id"],))
            row = cur.fetchone()
            parent_state = row["state"] if row else None
        job = plan(event, config, now, advanced=advanced, occupied_by=occupied_by, parent_state=parent_state)
        cur.execute(INSERT_SQL, {**job, "payload": Json(job["payload"])})
        created += cur.rowcount
        if job["state"] != "pending" and on_skip:
            on_skip(event, job)
    return created


INSERT_SQL = """INSERT INTO cryptopilot_deliveries
 (event_id,signal_id,kind,symbol,direction,timeframe,payload,deadline,state,detail,finished_at)
 VALUES (%(event_id)s,%(signal_id)s,%(kind)s,%(symbol)s,%(direction)s,%(timeframe)s,%(payload)s,
         %(deadline)s,%(state)s,%(detail)s,CASE WHEN %(state)s='pending' THEN NULL ELSE now() END)
 ON CONFLICT DO NOTHING"""

ATTEMPT_COUNT_SQL = """SELECT count(*) AS count FROM cryptopilot_attempts
 WHERE started_at > now()-interval '60 seconds'"""


def claim(cur, rate: int):
    """Reserva la siguiente entrega lista. Respeta el orden de llegada dentro de cada símbolo."""
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
    cur.execute("SELECT enabled,rate_limited_until FROM cryptopilot_control WHERE id=1 FOR UPDATE")
    control = cur.fetchone()
    if not control or not control["enabled"]:
        return None
    # Un envío interrumpido se repite con el mismo external_id; CryptoPilot no lo ejecuta dos veces.
    cur.execute("""UPDATE cryptopilot_deliveries SET state='retry',next_attempt_at=now(),
     detail='Trabajador interrumpido; mismo external_id'
     WHERE state='sending' AND started_at < now()-interval '60 seconds' AND deadline > now()""")
    cur.execute("""UPDATE cryptopilot_deliveries SET state='unknown',finished_at=now(),
     detail='Sin acuse final antes del vencimiento'
     WHERE state='sending' AND deadline <= now()""")
    cur.execute("""UPDATE cryptopilot_deliveries SET state='expired',finished_at=now(),
     detail=CASE WHEN kind='entry' THEN 'Vigencia agotada; no se opera una entrada antigua'
                 ELSE 'Vigencia agotada; cierre no enviado' END
     WHERE state IN ('pending','retry') AND deadline <= now()""")
    cur.execute(ATTEMPT_COUNT_SQL)
    if cur.fetchone()["count"] >= rate:
        return None
    cur.execute("SELECT 1 FROM cryptopilot_control WHERE id=1 AND rate_limited_until > now()")
    if cur.fetchone():
        return None
    # Un cierre nunca adelanta a una entrada anterior del mismo símbolo, ni al revés.
    cur.execute("""SELECT d.* FROM cryptopilot_deliveries d
     WHERE d.state IN ('pending','retry') AND d.next_attempt_at <= now() AND d.deadline > now()
     AND NOT EXISTS(SELECT 1 FROM cryptopilot_deliveries p
                    WHERE p.symbol=d.symbol AND p.id<d.id AND p.state IN ('pending','retry','sending'))
     ORDER BY d.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED""")
    job = cur.fetchone()
    if not job:
        return None
    cur.execute("""UPDATE cryptopilot_deliveries SET state='sending',attempts=attempts+1,started_at=now()
     WHERE id=%s RETURNING attempts""", (job["id"],))
    job["attempts"] = cur.fetchone()["attempts"]
    cur.execute("INSERT INTO cryptopilot_attempts(delivery_id) VALUES (%s) RETURNING id", (job["id"],))
    job["attempt_id"] = cur.fetchone()["id"]
    return job


def finish(cur, job: dict, result) -> str:
    state = result.state
    delay = max(result.retry_after, BACKOFF[min(job["attempts"] - 1, len(BACKOFF) - 1)])
    cur.execute("""UPDATE cryptopilot_attempts SET finished_at=now(),state=%s,http_status=%s,detail=%s WHERE id=%s""",
                (state, result.http, result.detail, job["attempt_id"]))
    cur.execute("""UPDATE cryptopilot_deliveries SET state=%s,http_status=%s,detail=%s,
     finished_at=CASE WHEN %s='retry' THEN NULL ELSE now() END,
     next_attempt_at=now()+%s*interval '1 second',
     remote_id=%s,clients=%s,duplicate=%s,remote_status=%s
     WHERE id=%s AND state='sending'""",
                (state, result.http, result.detail, state, delay, result.remote_id, result.clients,
                 result.duplicate, result.remote_status, job["id"]))
    if result.http == 429:
        cur.execute("""UPDATE cryptopilot_control SET rate_limited_until=GREATEST(COALESCE(rate_limited_until,now()),
         now()+%s*interval '1 second') WHERE id=1""", (max(10, result.retry_after),))
    return state
