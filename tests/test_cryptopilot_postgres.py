"""Integración SQL opcional de la cola de CryptoPilot con tablas TEMP; no cambia datos reales."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from cryptopilot_delivery import Result, settings
from cryptopilot_queue import SCHEMA, claim, configure, enqueue, finish

ENV = {"CRYPTOPILOT_ENABLED": "true", "CRYPTOPILOT_WEBHOOK_SECRET": "s3creto-largo-de-prueba"}
DELIVERED = Result("delivered", "Entregada", 201, "7", 2, False, "accepted")


@unittest.skipUnless(os.getenv("ONZA_TEST_DATABASE_URL"), "Optional PostgreSQL TEMP-table integration")
class PostgresCryptoPilotQueue(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect(os.environ["ONZA_TEST_DATABASE_URL"], connect_timeout=5)
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor(cursor_factory=RealDictCursor)
        self.cur.execute("""CREATE TEMP TABLE tv_events (id BIGSERIAL PRIMARY KEY, signal_id TEXT, event_type TEXT,
                            payload JSONB, received_at TIMESTAMPTZ DEFAULT now(), state TEXT DEFAULT 'applied')""")
        self.cur.execute(SCHEMA.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
        with patch.dict(os.environ, ENV):
            self.config = settings()
        self.now = datetime.now(timezone.utc)

    def event(self, kind, symbol="ETH", timeframe="1H", stamp="1790559000000", direction="LONG", age=0, state="applied"):
        sid = f"{symbol}USD.P_{timeframe}_{stamp}"
        payload = {"signalId": sid, "typeSignal": kind, "symbol": f"{symbol}USD.P", "direction": direction,
                   "timeframe": timeframe, "entry": 100, "leverage": 20, "price": 101, "roi": 20,
                   "stopLoss": {"price": 98 if direction == "LONG" else 102},
                   "takeProfits": [{"price": p} for p in ((101, 102, 103) if direction == "LONG" else (99, 98, 97))]}
        self.cur.execute("""INSERT INTO tv_events(signal_id,event_type,payload,received_at,state)
                            VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                         (sid, kind, Json(payload), self.now - timedelta(seconds=age), state))
        return self.cur.fetchone()["id"], sid

    def rows(self):
        self.cur.execute("SELECT signal_id, kind, state, detail FROM cryptopilot_deliveries ORDER BY id")
        return [(r["signal_id"], r["kind"], r["state"]) for r in self.cur.fetchall()]

    def deliver(self, result=DELIVERED):
        job = claim(self.cur, self.config.rate)
        self.assertIsNotNone(job)
        return job, finish(self.cur, job, result)

    def test_backlog_before_activation_is_never_sent(self):
        self.event("entry", stamp="1790559000001")
        configure(self.cur, True)
        self.assertEqual(enqueue(self.cur, self.config, self.now), 0)
        _, sid = self.event("entry", stamp="1790559000002")
        self.assertEqual(enqueue(self.cur, self.config, self.now), 1)
        self.assertEqual(self.rows(), [(sid, "entry", "pending")])
        # Repetir el sondeo no duplica la entrega.
        self.assertEqual(enqueue(self.cur, self.config, self.now), 0)

    def test_nothing_is_queued_or_claimed_while_disabled(self):
        configure(self.cur, False)
        self.event("entry")
        self.assertEqual(enqueue(self.cur, self.config, self.now), 0)
        self.assertIsNone(claim(self.cur, self.config.rate))

    def test_entry_then_close_full_cycle(self):
        configure(self.cur, True)
        _, sid = self.event("entry")
        enqueue(self.cur, self.config, self.now)
        job, state = self.deliver()
        self.assertEqual((job["kind"], job["payload"]["external_id"], state), ("entry", sid, "delivered"))
        self.assertNotIn("secret", job["payload"])
        self.event("close")
        enqueue(self.cur, self.config, self.now)
        job, state = self.deliver(Result("delivered", "Cierre en curso", 200, clients=2, remote_status="processing"))
        self.assertEqual((job["kind"], job["payload"]["side"], state), ("close", "LONG", "delivered"))
        self.assertEqual(self.rows(), [(sid, "entry", "delivered"), (sid, "close", "delivered")])

    def test_first_policy_blocks_other_timeframes_until_the_first_signal_ends(self):
        with patch.dict(os.environ, {**ENV, "CRYPTOPILOT_SAME_SYMBOL": "first"}):
            config = settings()
        configure(self.cur, True)
        _, first = self.event("entry", timeframe="1H")
        enqueue(self.cur, config, self.now)
        self.deliver()
        _, second = self.event("entry", timeframe="30M", stamp="1790559000500", direction="SHORT")
        enqueue(self.cur, config, self.now)
        self.assertEqual(self.rows()[-1], (second, "entry", "skipped"))
        # El cierre de la señal que no se envió tampoco se envía.
        self.event("close", timeframe="30M", stamp="1790559000500", direction="SHORT")
        enqueue(self.cur, config, self.now)
        self.assertEqual(self.rows()[-1], (second, "close", "skipped"))
        # Cuando Onza da por terminada la primera (SL), el símbolo queda libre.
        self.event("sl", timeframe="1H")
        _, third = self.event("entry", timeframe="30M", stamp="1790559000900")
        enqueue(self.cur, config, self.now)
        self.assertEqual(self.rows()[-1], (third, "entry", "pending"))

    def test_every_timeframe_of_a_symbol_is_sent_and_closed_on_its_own(self):
        """Por defecto: 1H en compra y 30M en venta del mismo símbolo se envían las
        dos, y el cierre de cada una lleva su propia señal."""
        configure(self.cur, True)
        _, first = self.event("entry", timeframe="1H")
        enqueue(self.cur, self.config, self.now)
        self.deliver()
        _, second = self.event("entry", timeframe="30M", stamp="1790559000500", direction="SHORT")
        enqueue(self.cur, self.config, self.now)
        self.assertEqual(self.rows()[-1], (second, "entry", "pending"))
        job, _ = self.deliver()
        self.assertEqual((job["payload"]["timeframe"], job["payload"]["side"]), ("30M", "SHORT"))
        self.event("close", timeframe="30M", stamp="1790559000500", direction="SHORT")
        enqueue(self.cur, self.config, self.now)
        job, state = self.deliver()
        self.assertEqual((job["kind"], job["payload"]["external_id"], job["payload"]["side"], state),
                         ("close", second, "SHORT", "delivered"))

    def test_a_close_never_overtakes_the_pending_entry_of_its_symbol(self):
        configure(self.cur, True)
        _, eth = self.event("entry", symbol="ETH")
        enqueue(self.cur, self.config, self.now)
        job = claim(self.cur, self.config.rate)
        # La entrada de ETH queda en reintento, con espera.
        finish(self.cur, job, Result("retry", "HTTP 503", 503, retry_after=60))
        # Cierre de ETH y entrada de BTC llegan después.
        self.cur.execute("""INSERT INTO cryptopilot_deliveries(event_id,signal_id,kind,symbol,direction,timeframe,payload,deadline)
                            VALUES (9001,%s,'close','ETHUSDT','LONG','1H','{}',now()+interval '10 minutes')""", (eth,))
        _, btc = self.event("entry", symbol="BTC")
        enqueue(self.cur, self.config, self.now)
        nxt = claim(self.cur, self.config.rate)
        self.assertEqual((nxt["symbol"], nxt["signal_id"]), ("BTCUSDT", btc))
        finish(self.cur, nxt, DELIVERED)
        self.assertIsNone(claim(self.cur, self.config.rate))   # el cierre de ETH sigue esperando a su entrada

    def test_expired_entries_are_not_sent(self):
        configure(self.cur, True)
        _, sid = self.event("entry", age=600)
        enqueue(self.cur, self.config, self.now)
        self.assertEqual(self.rows(), [(sid, "entry", "expired")])
        # Una entrada que vence mientras espera también se descarta al reclamar.
        _, late = self.event("entry", symbol="BTC")
        enqueue(self.cur, self.config, self.now)
        self.cur.execute("UPDATE cryptopilot_deliveries SET deadline=now()-interval '1 second' WHERE signal_id=%s", (late,))
        self.assertIsNone(claim(self.cur, self.config.rate))
        self.assertEqual(self.rows()[-1], (late, "entry", "expired"))

    def test_rate_budget_and_remote_rate_limit(self):
        configure(self.cur, True)
        for symbol in ("ETH", "BTC", "SOL"):
            self.event("entry", symbol=symbol)
        enqueue(self.cur, self.config, self.now)
        first = claim(self.cur, 2)
        finish(self.cur, first, DELIVERED)
        second = claim(self.cur, 2)
        self.assertIsNone(claim(self.cur, 2))            # cupo local agotado
        finish(self.cur, second, Result("retry", "HTTP 429", 429, retry_after=30))
        self.assertIsNone(claim(self.cur, 100))          # pausa pedida por el servidor
        self.cur.execute("SELECT rate_limited_until > now() AS paused FROM cryptopilot_control")
        self.assertTrue(self.cur.fetchone()["paused"])

    def test_pausing_discards_whatever_was_waiting(self):
        configure(self.cur, True)
        _, sid = self.event("entry")
        enqueue(self.cur, self.config, self.now)
        configure(self.cur, False)
        self.assertEqual(self.rows(), [(sid, "entry", "skipped")])
        configure(self.cur, True)
        self.assertEqual(enqueue(self.cur, self.config, self.now), 0)   # no se reenvía al reactivar


if __name__ == "__main__":
    unittest.main()
