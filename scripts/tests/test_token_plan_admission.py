"""Offline budget and dispatch tests using only tiny temporary SQLite files."""

import multiprocessing
import os
import sqlite3
import sys
import tempfile
import unittest
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_adapter as adapter
from token_plan_admission import Admission, AdmissionError, DebitEvidence, MeterReading

BINDING = "offline-binding-01234567"
OTHER_BINDING = "other-binding-0123456789"
ENDPOINT = "offline-wafer-us"
MODEL = "deepseek/deepseek-v4.1-flash"
CANONICAL = MODEL + "-20260910"
COST = 1460
HOLD = 3_280_240
DAY = 86_400
NOW = 20_000 * DAY
PROMPT = "Prompt must never enter SQLite. 為甚麼海水是鹹的？"
ANSWER = "Answer must never enter SQLite. 海水含有溶解的鹽。"
BODY = {
    "model": MODEL,
    "max_tokens": 8,
    "stream": False,
    "messages": [{"role": "user", "content": PROMPT}],
}


def digest(text):
    return sha256(text.encode()).hexdigest()


def logical(index):
    return f"offline-logical-request-{index:04d}"


def provider(index=1, *, streamed=False):
    reference = f"gen-offline-admission-{index}"
    client = Mock(spec=["endpoint_data", "chat", "generation"])
    client.endpoint_data.return_value = {
        "endpoints": [
            {
                "tag": "wafer/us",
                "model_id": MODEL,
                "provider_name": "Wafer",
                "endpoint_id": ENDPOINT,
                "status": 0,
                "context_length": 65536,
                "max_completion_tokens": 4096,
                "supported_parameters": ["max_tokens", "reasoning"],
                "pricing": {
                    "prompt": "0.00000005",
                    "completion": "0.00000048",
                    "input_cache_read": "0.000000018",
                },
            }
        ]
    }
    client.chat.return_value = {
        "model": MODEL,
        "object": "chat.completion",
        "id": reference,
        "created": NOW,
        "provider": "Wafer",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": ANSWER},
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            "prompt_tokens_details": {"cached_tokens": 0},
            "cost": Decimal("0.00000146"),
            "is_byok": False,
        },
    }
    client.generation.return_value = {
        "id": reference,
        "model": CANONICAL,
        "provider_name": "Wafer",
        "finish_reason": "stop",
        "cancelled": False,
        "streamed": streamed,
        "is_byok": False,
        "provider_responses": [
            {
                "status": 200,
                "provider_name": "Wafer",
                "endpoint_id": ENDPOINT,
                "model_permaslug": CANONICAL,
                "is_byok": False,
            }
        ],
        "native_tokens_prompt": 10,
        "native_tokens_completion": 2,
        "native_tokens_cached": 0,
        "total_cost": Decimal("0.00000146"),
    }
    return client


def meter_for(binding, *, total=0, debit_index=1):
    meter = Mock(spec=["before", "debit"])
    meter.before.return_value = MeterReading(binding, total, True, True)
    meter.debit.side_effect = lambda _, generation: DebitEvidence(
        binding,
        generation,
        digest(f"independent-offline-debit-{debit_index}"),
        COST,
        total + COST,
    )
    return meter


def child_dispatch(path, binding_digest, entered, release):
    ledger = Admission(path, clock=lambda: NOW)
    client = provider()
    original = client.chat.return_value

    def chat(_):
        entered.set()
        if release is None:
            os._exit(19)
        if not release.wait(10):
            raise TimeoutError("test synchronization")
        return original

    client.chat.side_effect = chat
    decision = ledger.run(
        BINDING,
        logical(1),
        BODY,
        client,
        endpoint_id=ENDPOINT,
        meter=meter_for(binding_digest),
    )
    if decision.state != "settled":
        raise AssertionError(decision.state)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="tp-admission-"))
        )
        self.path = self.root / "admission.sqlite"
        self.now = NOW
        self.ledger = Admission(self.path, clock=lambda: self.now)
        self.binding = self.ledger.register(
            BINDING,
            daily_nano=2 * HOLD,
            lifetime_nano=4 * HOLD,
        )
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("offline only"))
        )
        self.assertEqual(
            int(adapter.prepare_request(BODY).max_cost_usd * 1_000_000_000), HOLD
        )

    def tearDown(self):
        self.assertLess(sum(p.stat().st_size for p in self.root.iterdir()), 1024 * 1024)

    def dispatch(
        self, index=1, *, client=None, meter=None, binding=BINDING, ledger=None
    ):
        if client is None:
            client = provider(index)
        if meter is None:
            meter = meter_for(self.binding, debit_index=index)
        return (ledger or self.ledger).run(
            binding,
            logical(index),
            BODY,
            client,
            endpoint_id=ENDPOINT,
            meter=meter,
        )

    def test_real_adapter_integration_commits_hold_before_dispatch_and_reply_after_debit(
        self,
    ):
        client = provider()
        meter = meter_for(self.binding)
        reply = client.chat.return_value
        original_debit = meter.debit.side_effect

        def chat(payload):
            self.assertEqual(payload["messages"][0]["content"], PROMPT)
            reopened = Admission(self.path, clock=lambda: self.now)
            self.assertEqual(reopened.lookup(logical(1))["state"], "in_flight")
            self.assertEqual(reopened.budget(BINDING)["reserved_nano"], HOLD)
            return reply

        def debit(binding, generation):
            self.assertEqual(self.ledger.lookup(logical(1))["state"], "in_flight")
            return original_debit(binding, generation)

        client.chat.side_effect = chat
        meter.debit.side_effect = debit
        result = self.dispatch(client=client, meter=meter)
        self.assertEqual(result.state, "settled")
        self.assertEqual(result.charged_nano, COST)
        self.assertEqual(result.reply["choices"][0]["message"]["content"], ANSWER)
        self.assertNotIn(ANSWER, repr(result))
        meter.before.assert_called_once_with(self.binding)
        meter.debit.assert_called_once_with(self.binding, result.generation_sha256)
        client.chat.assert_called_once()
        reopened = Admission(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.budget(BINDING)["confirmed_nano"], COST)
        self.assertEqual(reopened.budget(BINDING)["reserved_nano"], 0)
        self.assertEqual(reopened.lookup(logical(1))["digest"], result.request_sha256)
        persisted = self.path.read_bytes()
        for value in (BINDING, logical(1), PROMPT, ANSWER, "gen-offline-admission-1"):
            self.assertNotIn(value.encode(), persisted)

    def test_denials_precede_adapter_or_paid_call(self):
        client = provider()
        meter = meter_for(self.binding)
        with self.assertRaises(adapter.AdapterError):
            self.ledger.run(
                BINDING,
                logical(1),
                dict(BODY, stream=True),
                client,
                endpoint_id=ENDPOINT,
                meter=meter,
            )
        with self.assertRaisesRegex(AdmissionError, "endpoint_binding"):
            self.ledger.run(
                BINDING, logical(1), BODY, client, endpoint_id="", meter=meter
            )
        meter.before.assert_not_called()
        for reading in (
            MeterReading(self.binding, True, True, True),
            MeterReading(self.binding, 0.0, True, True),
            MeterReading(self.binding, 0, False, True),
            MeterReading(self.binding, 0, True, False),
            MeterReading("other", 0, True, True),
        ):
            with (
                self.subTest(reading=reading),
                self.assertRaisesRegex(AdmissionError, "meter_unverified"),
            ):
                meter.before.return_value = reading
                self.dispatch(client=client, meter=meter)
        meter.before.return_value = MeterReading(self.binding, 1, True, True)
        with self.assertRaisesRegex(AdmissionError, "meter_mismatch"):
            self.dispatch(client=client, meter=meter)
        self.assertIsNone(self.ledger.lookup(logical(1)))
        client.endpoint_data.assert_not_called()
        client.chat.assert_not_called()

    def test_fixed_caps_daily_rollover_lifetime_and_clock_rollback(self):
        binding = self.ledger.register(
            OTHER_BINDING,
            daily_nano=HOLD,
            lifetime_nano=HOLD + COST,
        )
        with self.assertRaisesRegex(AdmissionError, "caps_changed"):
            self.ledger.register(
                OTHER_BINDING, daily_nano=HOLD + 1, lifetime_nano=HOLD + COST
            )
        for invalid in (True, 0.0, -1, 2**63):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(AdmissionError, "invalid_caps"),
            ):
                self.ledger.register(
                    "unused-binding-0123456789", daily_nano=invalid, lifetime_nano=HOLD
                )
        decision = self.dispatch(binding=OTHER_BINDING, meter=meter_for(binding))
        self.assertEqual(decision.state, "settled")
        meter = meter_for(binding, total=COST, debit_index=2)
        client = provider(2)
        with self.assertRaisesRegex(AdmissionError, "daily_cap"):
            self.dispatch(2, client=client, binding=OTHER_BINDING, meter=meter)
        client.chat.assert_not_called()
        self.now += DAY
        self.assertEqual(
            self.dispatch(2, client=client, binding=OTHER_BINDING, meter=meter).state,
            "settled",
        )
        self.now += DAY
        client = provider(3)
        with self.assertRaisesRegex(AdmissionError, "lifetime_cap"):
            self.dispatch(
                3,
                client=client,
                binding=OTHER_BINDING,
                meter=meter_for(binding, total=2 * COST),
            )
        self.now -= DAY
        with self.assertRaisesRegex(AdmissionError, "clock_rollback"):
            self.dispatch(
                4,
                client=client,
                binding=OTHER_BINDING,
                meter=meter_for(binding, total=2 * COST),
            )
        client.chat.assert_not_called()
        self.assertEqual(self.ledger.budget(OTHER_BINDING)["confirmed_nano"], 2 * COST)
        self.assertEqual(
            self.ledger.register(
                OTHER_BINDING, daily_nano=HOLD, lifetime_nano=HOLD + COST
            ),
            binding,
        )

    def test_exact_integral_amount_accepts_decimal_trailing_zeroes(self):
        client = provider()
        client.chat.return_value["usage"]["cost"] = Decimal("0.000001460000")
        client.generation.return_value["total_cost"] = Decimal("0.000001460000")
        self.assertEqual(self.dispatch(client=client).charged_nano, COST)

    def test_reply_generation_must_match_adapter_and_independent_evidence(self):
        client = provider()
        prepared = adapter.prepare_request(BODY)
        valid = adapter.execute(prepared, client, endpoint_id=ENDPOINT)
        forged = adapter.Result(
            dict(valid.reply, id="gen-mismatched-offline"), valid.evidence
        )
        meter = meter_for(self.binding)
        with patch("token_plan_adapter.execute", return_value=forged):
            result = self.dispatch(client=client, meter=meter)
        self.assertEqual((result.state, result.reason), ("unknown", "adapter_evidence"))
        self.assertIsNone(result.reply)
        meter.debit.assert_not_called()

    def test_global_logical_id_replay_does_not_touch_existing_settlement(self):
        self.assertEqual(self.dispatch().state, "settled")
        prior = self.ledger.lookup(logical(1))
        binding = self.ledger.register(
            OTHER_BINDING, daily_nano=HOLD, lifetime_nano=HOLD
        )
        client, meter = provider(2), meter_for(binding)
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch(client=client, meter=meter, binding=OTHER_BINDING)
        meter.before.assert_not_called()
        client.chat.assert_not_called()
        self.assertEqual(self.ledger.lookup(logical(1)), prior)
        self.assertEqual(self.ledger.budget(BINDING)["confirmed_nano"], COST)

    def test_unrelated_versioned_sqlite_file_is_left_untouched(self):
        unrelated = self.root / "unrelated.sqlite"
        with sqlite3.connect(unrelated) as db:
            db.execute("CREATE TABLE existing_records (amount INTEGER)")
            db.execute("INSERT INTO existing_records VALUES (17)")
            db.execute("PRAGMA user_version = 1")
        previous = unrelated.read_bytes()
        with self.assertRaisesRegex(AdmissionError, "unknown_schema"):
            Admission(unrelated)
        self.assertEqual(unrelated.read_bytes(), previous)

    def test_replayed_generation_or_debit_cannot_settle_another_request(self):
        self.assertEqual(self.dispatch().state, "settled")
        settled = self.ledger.lookup(logical(1))
        replay_generation = self.dispatch(
            2,
            client=provider(1),
            meter=meter_for(self.binding, total=COST, debit_index=2),
        )
        self.assertEqual(
            (replay_generation.state, replay_generation.reason),
            ("unknown", "generation_replay"),
        )
        self.assertIsNone(replay_generation.reply)
        self.now += DAY
        replay_debit = self.dispatch(3, meter=meter_for(self.binding, total=COST))
        self.assertEqual(
            (replay_debit.state, replay_debit.reason), ("unknown", "debit_replay")
        )
        self.assertIsNone(replay_debit.reply)
        self.assertEqual(self.ledger.lookup(logical(1)), settled)
        self.assertEqual(self.ledger.budget(BINDING)["confirmed_nano"], COST)
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], 2 * HOLD)

    def test_missing_or_mismatched_independent_debit_retains_hold(self):
        client = provider()
        meter = meter_for(self.binding)
        meter.debit.side_effect = None
        meter.debit.return_value = DebitEvidence(
            self.binding,
            digest("gen-offline-admission-1"),
            digest("debit"),
            COST,
            COST - 1,
        )
        result = self.dispatch(client=client, meter=meter)
        self.assertEqual((result.state, result.reason), ("unknown", "debit_mismatch"))
        self.assertIsNone(result.reply)
        client.chat.assert_called_once()
        meter.debit.side_effect = OSError("private meter error")
        result = self.dispatch(2, meter=meter)
        self.assertEqual(
            (result.state, result.reason), ("unknown", "debit_unavailable")
        )
        self.assertIsNone(result.reply)
        self.assertNotIn("private meter error", repr(result))
        self.now += DAY
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], 2 * HOLD)
        with self.assertRaisesRegex(AdmissionError, "daily_cap"):
            self.dispatch(3)
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch(2)

    def test_adapter_uncertainty_and_review_keep_full_hold(self):
        client = provider()
        client.chat.side_effect = TimeoutError("member data")
        meter = meter_for(self.binding)
        unknown = self.dispatch(client=client, meter=meter)
        self.assertEqual(unknown.state, "unknown")
        self.assertIsNone(unknown.reply)
        client.chat.assert_called_once()
        review = self.dispatch(2, client=provider(2, streamed=True), meter=meter)
        self.assertEqual(review.state, "review_held")
        self.assertIsNone(review.reply)
        meter.debit.assert_not_called()
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], 2 * HOLD)
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch(2)

    def test_pre_dispatch_release_leaves_terminal_tombstone(self):
        client = provider()
        client.endpoint_data.return_value = {"endpoints": []}
        meter = meter_for(self.binding)
        result = self.dispatch(client=client, meter=meter)
        self.assertEqual(result.state, "released")
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], 0)
        client.chat.assert_not_called()
        meter.debit.assert_not_called()
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch()

    def test_crossing_day_leaves_unknown_and_prevents_rollback(self):
        client = provider()
        reply = client.chat.return_value

        def chat(_):
            self.now += DAY
            return reply

        client.chat.side_effect = chat
        result = self.dispatch(client=client)
        self.assertEqual(
            (result.state, result.reason), ("unknown", "clock_window_changed")
        )
        self.assertIsNone(result.reply)
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], HOLD)
        self.now -= DAY
        with self.assertRaisesRegex(AdmissionError, "clock_rollback"):
            self.dispatch(2)

    def test_sql_settlement_rollback_keeps_old_settlement_and_marks_unknown(self):
        self.assertEqual(self.dispatch().state, "settled")
        prior = self.ledger.lookup(logical(1))
        with sqlite3.connect(self.path) as db:
            db.execute("""
                CREATE TRIGGER interrupt_settlement BEFORE UPDATE ON requests
                WHEN NEW.state = 'settled'
                BEGIN SELECT RAISE(ABORT, 'test transaction rollback'); END
            """)
        client = provider(2)
        result = self.dispatch(
            2, client=client, meter=meter_for(self.binding, total=COST, debit_index=2)
        )
        self.assertEqual(
            (result.state, result.reason), ("unknown", "settlement_unconfirmed")
        )
        self.assertIsNone(result.reply)
        client.chat.assert_called_once()
        self.assertEqual(self.ledger.lookup(logical(1)), prior)
        self.assertEqual(self.ledger.budget(BINDING)["confirmed_nano"], COST)
        self.assertEqual(self.ledger.budget(BINDING)["reserved_nano"], HOLD)
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch(2)

    def test_one_in_flight_across_independent_processes_and_bindings(self):
        ctx = multiprocessing.get_context("fork")
        entered, release = ctx.Event(), ctx.Event()
        child = ctx.Process(
            target=child_dispatch, args=(self.path, self.binding, entered, release)
        )
        other = self.ledger.register(OTHER_BINDING, daily_nano=HOLD, lifetime_nano=HOLD)
        child.start()
        try:
            self.assertTrue(entered.wait(5))
            client, meter = provider(2), meter_for(other, debit_index=2)
            with self.assertRaisesRegex(AdmissionError, "dispatch_in_flight"):
                self.dispatch(2, client=client, meter=meter, binding=OTHER_BINDING)
            client.chat.assert_not_called()
            meter.before.assert_not_called()
            with self.assertRaisesRegex(AdmissionError, "request_used"):
                self.dispatch()
        finally:
            release.set()
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
        self.assertEqual(child.exitcode, 0)
        self.assertEqual(self.ledger.lookup(logical(1))["state"], "settled")
        self.assertEqual(
            self.dispatch(2, client=client, meter=meter, binding=OTHER_BINDING).state,
            "settled",
        )

    def test_process_crash_leaves_durable_dispatch_fence(self):
        ctx = multiprocessing.get_context("fork")
        entered = ctx.Event()
        child = ctx.Process(
            target=child_dispatch, args=(self.path, self.binding, entered, None)
        )
        child.start()
        try:
            self.assertTrue(entered.wait(5))
        finally:
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
        self.assertEqual(child.exitcode, 19)
        reopened = Admission(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.lookup(logical(1))["state"], "in_flight")
        self.assertEqual(reopened.budget(BINDING)["reserved_nano"], HOLD)
        with self.assertRaisesRegex(AdmissionError, "dispatch_in_flight"):
            self.dispatch(2, ledger=reopened)
        with self.assertRaisesRegex(AdmissionError, "request_used"):
            self.dispatch(ledger=reopened)


if __name__ == "__main__":
    unittest.main()
