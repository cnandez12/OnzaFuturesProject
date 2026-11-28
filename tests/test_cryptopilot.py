"""Entrega a CryptoPilot AI: contrato, clasificación de respuestas y decisiones de la cola."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

from onza_contract import canonicalize
import cryptopilot_delivery as delivery
from cryptopilot_delivery import (CLOSE_URL, ENTRY_URL, adapt_close, adapt_entry, close_result,
                                  entry_result, send, settings)
from cryptopilot_queue import SCHEMA, plan

ENV = {"CRYPTOPILOT_ENABLED": "true", "CRYPTOPILOT_WEBHOOK_SECRET": "s3creto-largo-de-prueba"}
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def entry_payload(symbol="ETHUSDT.P", direction="LONG", timeframe="1H", stamp="1790559000000"):
    long = direction == "LONG"
    return canonicalize({
        "signalId": f"{symbol}_{timeframe}_{stamp}", "typeSignal": "entry", "symbol": symbol,
        "direction": direction, "entry": 100, "leverage": 20, "timeframe": timeframe,
        "stopLoss": {"price": 98 if long else 102},
        "takeProfits": [{"price": p} for p in ((101, 102, 103) if long else (99, 98, 97))],
    })


def close_payload(symbol="ETHUSDT.P", direction="LONG", timeframe="1H", stamp="1790559000000"):
    return canonicalize({
        "signalId": f"{symbol}_{timeframe}_{stamp}", "typeSignal": "close", "symbol": symbol,
        "direction": direction, "entry": 100, "leverage": 20, "timeframe": timeframe,
        "price": 101, "roi": 20,
    })


def response(status, body=None, headers=None):
    mock = Mock(status_code=status, headers=headers or {})
    if body is None:
        mock.json.side_effect = ValueError()
    else:
        mock.json.return_value = body
    return mock


def config(**overrides):
    with patch.dict(os.environ, {**ENV, **overrides}, clear=False):
        return settings()


def event(payload, event_id=10, age_seconds=5):
    return {"id": event_id, "signal_id": payload["signalId"], "event_type": payload["typeSignal"],
            "payload": payload, "received_at": NOW - timedelta(seconds=age_seconds)}


class ContractTests(unittest.TestCase):
    def test_entry_is_translated_to_the_cryptopilot_webhook_format(self):
        body = adapt_entry(entry_payload())
        self.assertEqual(body, {
            "symbol": "ETHUSDT", "side": "LONG", "entry": 100.0, "stop_loss": 98.0,
            "take_profits": [101.0, 102.0, 103.0], "leverage": 20,
            "external_id": "ETHUSD.P_1H_1790559000000", "timeframe": "1H",
        })

    def test_short_entry_keeps_descending_targets(self):
        body = adapt_entry(entry_payload(direction="SHORT"))
        self.assertEqual((body["side"], body["stop_loss"], body["take_profits"]),
                         ("SHORT", 102.0, [99.0, 98.0, 97.0]))

    def test_close_carries_the_direction_so_only_that_side_is_closed(self):
        self.assertEqual(adapt_close(close_payload(direction="SHORT")), {
            "symbol": "ETHUSDT", "action": "close", "side": "SHORT",
            "external_id": "ETHUSD.P_1H_1790559000000",
        })

    def test_tp_and_sl_events_are_never_sent(self):
        tp = dict(close_payload(), typeSignal="tp1")
        with self.assertRaises(ValueError):
            adapt_entry(tp)
        with self.assertRaises(ValueError):
            adapt_close(tp)

    def test_incoherent_levels_are_rejected_before_sending(self):
        broken = entry_payload()
        broken["stopLoss"]["price"] = 105
        with self.assertRaises(ValueError):
            adapt_entry(broken)

    def test_the_secret_is_never_part_of_a_stored_body(self):
        self.assertNotIn("secret", adapt_entry(entry_payload()))
        self.assertNotIn("secret", adapt_close(close_payload()))
        self.assertNotIn("secret", SCHEMA.lower())


class SettingsTests(unittest.TestCase):
    def test_defaults_are_conservative(self):
        cfg = config()
        self.assertEqual((cfg.expires, cfg.close_expires, cfg.policy), (3, 15, "all"))
        self.assertEqual(cfg.timeframes, frozenset({"15M", "30M", "1H", "4H"}))

    def test_disabled_unless_explicitly_true(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(delivery.enabled())
        with patch.dict(os.environ, {"CRYPTOPILOT_ENABLED": "TRUE"}):
            self.assertTrue(delivery.enabled())

    def test_missing_or_placeholder_secret_blocks_the_worker(self):
        for value in ("", "0", "false", "changeme"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config(CRYPTOPILOT_WEBHOOK_SECRET=value)

    def test_the_destination_cannot_be_redirected(self):
        with self.assertRaises(ValueError):
            config(CRYPTOPILOT_URL="http://otro-host.example/api/v1/signals/provider")

    def test_invalid_options_are_rejected(self):
        for override in ({"CRYPTOPILOT_TIMEFRAMES": "5M"}, {"CRYPTOPILOT_SAME_SYMBOL": "latest"},
                         {"CRYPTOPILOT_EXPIRES_MINUTES": "0"}, {"CRYPTOPILOT_EXPIRES_MINUTES": "abc"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                config(**override)


class SendTests(unittest.TestCase):
    def setUp(self):
        self.body = adapt_entry(entry_payload())
        self.accepted = {"id": 7, "symbol": "ETHUSDT", "external_id": self.body["external_id"],
                         "clients_targeted": 3, "duplicate": False}

    def post(self, kind="entry", body=None, **mock):
        transport = Mock(**mock)
        with patch.dict(os.environ, ENV):
            result = send(kind, body or self.body, ENV["CRYPTOPILOT_WEBHOOK_SECRET"], transport=transport)
        return result, transport

    def test_secret_is_added_only_at_the_http_boundary(self):
        result, transport = self.post(return_value=response(201, self.accepted))
        self.assertEqual(result.state, "delivered")
        url = transport.call_args.args[0]
        sent = transport.call_args.kwargs["json"]
        self.assertEqual(url, ENTRY_URL)
        self.assertEqual(sent["secret"], ENV["CRYPTOPILOT_WEBHOOK_SECRET"])
        self.assertNotIn("secret", self.body)
        self.assertFalse(transport.call_args.kwargs["allow_redirects"])

    def test_nothing_is_sent_while_disabled(self):
        transport = Mock()
        with patch.dict(os.environ, {"CRYPTOPILOT_ENABLED": "false"}):
            result = send("entry", self.body, "x", transport=transport)
        self.assertEqual(result.state, "skipped")
        transport.assert_not_called()

    def test_accepted_entry_records_the_remote_signal(self):
        result, _ = self.post(return_value=response(201, self.accepted))
        self.assertEqual((result.state, result.remote_id, result.clients, result.duplicate),
                         ("delivered", "7", 3, False))

    def test_repeated_entry_is_confirmed_as_duplicate_not_executed_again(self):
        result, _ = self.post(return_value=response(200, {**self.accepted, "duplicate": True, "clients_targeted": 0}))
        self.assertEqual((result.state, result.duplicate), ("delivered", True))

    def test_lost_connection_is_retried_because_the_external_id_makes_it_safe(self):
        for error in (requests.ConnectionError(), requests.ReadTimeout(), requests.ConnectTimeout()):
            with self.subTest(error=type(error).__name__):
                result, _ = self.post(side_effect=error)
                self.assertEqual(result.state, "retry")

    def test_server_errors_and_rate_limits_are_retried(self):
        for status in (500, 502, 503, 404):
            with self.subTest(status=status):
                self.assertEqual(self.post(return_value=response(status))[0].state, "retry")
        limited, _ = self.post(return_value=response(429, headers={"Retry-After": "45"}))
        self.assertEqual((limited.state, limited.retry_after), ("retry", 45))

    def test_wrong_secret_is_retried_until_the_entry_expires(self):
        result, _ = self.post(return_value=response(403, {"detail": "Webhook secret inválido"}))
        self.assertEqual((result.state, result.retry_after), ("retry", 30))

    def test_validation_errors_are_final(self):
        result, _ = self.post(return_value=response(422, {"detail": "invalid"}))
        self.assertEqual(result.state, "failed")

    def test_an_acknowledgement_for_another_symbol_is_not_trusted(self):
        for body in ({**self.accepted, "symbol": "BTCUSDT"}, {**self.accepted, "external_id": "OTRA"},
                     {**self.accepted, "id": 0}, None):
            with self.subTest(body=body):
                self.assertEqual(entry_result(self.body, response(201, body)).state, "retry")

    def test_close_goes_to_the_close_endpoint_and_accepts_both_answers(self):
        body = adapt_close(close_payload())
        for remote in ("processing", "no_trades"):
            with self.subTest(remote=remote):
                result, transport = self.post("close", body, return_value=response(
                    200, {"status": remote, "symbol": "ETHUSDT", "users_affected": 2}))
                self.assertEqual((result.state, result.remote_status), ("delivered", remote))
                self.assertEqual(transport.call_args.args[0], CLOSE_URL)

    def test_close_while_the_engine_is_down_is_retried(self):
        body = adapt_close(close_payload())
        self.assertEqual(close_result(body, response(503, {"detail": "Motor no disponible"})).state, "retry")


class PlanTests(unittest.TestCase):
    def decide(self, payload, cfg=None, **context):
        defaults = {"advanced": False, "occupied_by": None, "parent_state": None}
        return plan(event(payload, age_seconds=context.pop("age", 5)), cfg or config(), NOW,
                    **{**defaults, **context})

    def test_fresh_entry_is_queued_with_a_short_deadline(self):
        job = self.decide(entry_payload())
        self.assertEqual((job["state"], job["kind"], job["symbol"], job["direction"]),
                         ("pending", "entry", "ETHUSDT", "LONG"))
        self.assertLessEqual(job["deadline"] - NOW, timedelta(minutes=3))

    def test_old_entry_is_never_traded_late(self):
        self.assertEqual(self.decide(entry_payload(), age=600)["state"], "expired")

    def test_entry_that_already_moved_on_is_not_opened(self):
        self.assertEqual(self.decide(entry_payload(), advanced=True)["state"], "skipped")

    def test_every_timeframe_of_a_symbol_is_sent_by_default(self):
        """Cada temporalidad es una operación aparte: otra señal del símbolo no la bloquea."""
        for direction in ("LONG", "SHORT"):
            job = self.decide(entry_payload(timeframe="30M", direction=direction),
                              occupied_by="ETHUSD.P_1H_1790559000000")
            self.assertEqual((job["state"], job["payload"]["timeframe"]), ("pending", "30M"))

    def test_first_policy_holds_back_other_signals_of_a_busy_symbol(self):
        cfg = config(CRYPTOPILOT_SAME_SYMBOL="first")
        job = self.decide(entry_payload(timeframe="30M"), cfg, occupied_by="ETHUSD.P_1H_1790559000000")
        self.assertEqual(job["state"], "skipped")
        self.assertIn("ocupado", job["detail"])

    def test_entry_without_a_valid_timeframe_is_not_sent(self):
        payload = entry_payload()
        payload["timeframe"] = ""
        self.assertEqual(self.decide(payload)["state"], "failed")

    def test_timeframe_filter(self):
        cfg = config(CRYPTOPILOT_TIMEFRAMES="1H,4H")
        self.assertEqual(self.decide(entry_payload(timeframe="15M"), cfg)["state"], "skipped")
        self.assertEqual(self.decide(entry_payload(timeframe="4H"), cfg)["state"], "pending")

    def test_close_is_sent_only_for_an_entry_that_reached_cryptopilot(self):
        self.assertEqual(self.decide(close_payload(), parent_state="delivered")["state"], "pending")
        for parent in (None, "skipped", "expired", "failed", "pending"):
            with self.subTest(parent=parent):
                self.assertEqual(self.decide(close_payload(), parent_state=parent)["state"], "skipped")

    def test_late_close_is_not_sent(self):
        self.assertEqual(self.decide(close_payload(), parent_state="delivered", age=3600)["state"], "expired")

    def test_unusable_event_is_marked_failed_without_raising(self):
        broken = entry_payload()
        broken["takeProfits"] = broken["takeProfits"][:2]
        self.assertEqual(self.decide(broken)["state"], "failed")


if __name__ == "__main__":
    unittest.main()
