"""Publicador exclusivo de CryptoPilot AI.

Proceso aparte: el receptor, Telegram, VORZA y el panel nunca esperan su HTTP ni
dependen de él. Crea sus propias tablas al arrancar y solo lee `tv_events`.

    python cryptopilot_worker.py            # proceso de entrega
    python cryptopilot_worker.py status     # resumen de la cola (sin claves)
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone

import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

from audit_log import audit, audit_wait
from cryptopilot_delivery import enabled, send, settings
from cryptopilot_queue import claim, configure, enqueue as queue_events, finish, install

load_dotenv()


def connect():
    return psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=5)


def prepare(active: bool) -> None:
    """Crea las tablas propias y guarda el interruptor. Idempotente."""
    with connect() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT 1 FROM onza_project_meta WHERE project = 'onza-futures'")
        if cur.fetchone() is None:
            raise RuntimeError("La base no pertenece a Onza Futures Project")
        install(cur)
        configure(cur, active)


def _skipped(event, job) -> None:
    audit("CRYPTOPILOT OMITIDO", event["payload"], event["id"], canal="cryptopilot",
          entrega=job["kind"], estado=job["state"], motivo=job["detail"])


def enqueue(config) -> int:
    with connect() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        return queue_events(cur, config, datetime.now(timezone.utc), on_skip=_skipped)


def deliver_one(config) -> bool:
    if not enabled():
        return False
    with connect() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        job = claim(cur, config.rate)
    if not job:
        return False
    result = send(job["kind"], job["payload"], config.secret)
    with connect() as conn, conn.cursor() as cur:
        state = finish(cur, job, result)
    audit("CRYPTOPILOT RESULTADO", event_id=job["event_id"], signalId=job["signal_id"], canal="cryptopilot",
          entrega=job["kind"], simbolo=job["symbol"], direccion=job["direction"], temporalidad=job["timeframe"],
          estado=state, http=result.http, detalle=result.detail, intento=job["attempts"],
          remote_id=result.remote_id, clientes=result.clients, duplicado=result.duplicate)
    return True


def main() -> None:
    audit("WORKER INICIADO", canal="cryptopilot")
    prepared = None
    while True:
        try:
            active = enabled()
            if prepared is not active:
                prepare(active)
                prepared = active
            if not active:
                audit_wait("CRYPTOPILOT DESACTIVADO", canal="cryptopilot",
                           motivo="Sin entregas ni reenvio de acumulados")
                time.sleep(5)
                continue
            try:
                config = settings()
            except ValueError as exc:
                audit_wait("CRYPTOPILOT CONFIGURACION PENDIENTE", canal="cryptopilot", motivo=str(exc))
                time.sleep(5)
                continue
            enqueue(config)
            if not deliver_one(config):
                time.sleep(1)
        except (psycopg2.Error, OSError, RuntimeError, KeyError, ValueError) as exc:
            prepared = None
            audit_wait("CRYPTOPILOT WORKER ERROR", canal="cryptopilot", error=type(exc).__name__)
            time.sleep(3)


def status() -> None:
    """Resumen legible de la cola. No imprime el secreto ni los cuerpos enviados."""
    try:
        config_state = "configurado"
        settings()
    except ValueError as exc:
        config_state = str(exc)
    print("CRYPTOPILOT_ENABLED:", enabled(), "| configuracion:", config_state)
    with connect() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT to_regclass('public.cryptopilot_deliveries') AS t")
        if cur.fetchone()["t"] is None:
            print("Aun no hay tablas: el worker no ha arrancado en esta base.")
            return
        cur.execute("SELECT enabled, first_event_id, updated_at FROM cryptopilot_control WHERE id=1")
        print("interruptor en base:", dict(cur.fetchone() or {}))
        cur.execute("SELECT kind, state, count(*) AS total FROM cryptopilot_deliveries GROUP BY kind, state ORDER BY kind, state")
        for row in cur.fetchall():
            print("  %-6s %-10s %s" % (row["kind"], row["state"], row["total"]))
        cur.execute("""SELECT id, kind, signal_id, state, http_status, attempts, detail, created_at
                       FROM cryptopilot_deliveries ORDER BY id DESC LIMIT 15""")
        print("ultimas entregas:")
        for row in cur.fetchall():
            print("  #%s %s %s -> %s (http=%s, intentos=%s) %s" % (
                row["id"], row["kind"], row["signal_id"], row["state"], row["http_status"],
                row["attempts"], row["detail"] or ""))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        status()
    else:
        main()
