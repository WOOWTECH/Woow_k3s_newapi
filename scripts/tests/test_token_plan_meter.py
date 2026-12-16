"""Offline tests of exact /key reconciliation and admission integration."""

import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_admission as admission
from token_plan_meter import KeyScope, MeterError, OpenRouterMeter, PostedDebit

BINDING = "a" * 64
WINDOW = "b" * 64
GENERATION = "c" * 64
DEBIT = "d" * 64
LABEL = "sk-or-v1-Ab1...xY9"  # Synthetic masked label, never an inference credential.
LIMIT_NANO = 30_000_000
COST_NANO = 1460


def usd(nano):
    return Decimal(f"{nano}e-9")


def snapshot(used=0, **override):
    return {
        "label": LABEL,
        "limit": usd(LIMIT_NANO),
        "limit_remaining": usd(LIMIT_NANO - used),
        "usage": usd(used) if used else 0,
        "limit_reset": None,
        "is_management_key": False,
        "is_provisioning_key": False,
        "disabled": False,
        "include_byok_in_limit": False,
        "byok_usage": 0,
        "byok_usage_daily": 0,
        "byok_usage_weekly": 0,
        "byok_usage_monthly": 0,
        **override,
    }


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("offline only"))
        )
        self.client = Mock(spec=["key_info", "matches_key_label"])
        self.client.matches_key_label.return_value = True
        self.authority = Mock(spec=["scope", "debit"])
        self.scope = KeyScope(BINDING, WINDOW, LIMIT_NANO, True, True, True)
        self.record = PostedDebit(BINDING, WINDOW, GENERATION, DEBIT, COST_NANO, False)
        self.authority.scope.return_value = self.scope
        self.authority.debit.return_value = self.record
        self.sleep = Mock()

    def make_meter(self, binding=BINDING):
        return OpenRouterMeter(
            self.client,
            self.authority,
            binding_sha256=binding,
            key_label=LABEL,
            hard_limit_nano=LIMIT_NANO,
            sleep=self.sleep,
        )

    def test_two_key_snapshots_and_authoritative_debit(self):
        self.client.key_info.side_effect = [snapshot(200), snapshot(200 + COST_NANO)]
        meter = self.make_meter()
        self.assertEqual(
            meter.before(BINDING), admission.MeterReading(BINDING, 200, True, True)
        )
        reading = meter.debit(BINDING, GENERATION)
        self.assertEqual(
            reading,
            admission.DebitEvidence(
                BINDING, GENERATION, DEBIT, COST_NANO, 200 + COST_NANO
            ),
        )
        self.assertEqual(self.client.key_info.call_count, 2)
        self.assertEqual(
            self.client.matches_key_label.call_args_list, [call(LABEL), call(LABEL)]
        )
        self.authority.debit.assert_called_once_with(BINDING, WINDOW, GENERATION)
        self.assertEqual(self.authority.scope.call_args_list, [call(BINDING)] * 4)
        self.sleep.assert_not_called()
        self.assertNotIn(LABEL, repr(reading))
        with self.assertRaisesRegex(MeterError, "^opening_required$"):
            meter.debit(BINDING, GENERATION)
        with self.assertRaisesRegex(MeterError, "^meter_used$"):
            meter.before(BINDING)

    def test_exactly_exhausted_after_is_valid_but_opening_exhausted_is_not(self):
        self.client.key_info.side_effect = [
            snapshot(LIMIT_NANO - COST_NANO),
            snapshot(LIMIT_NANO),
        ]
        meter = self.make_meter()
        meter.before(BINDING)
        self.assertEqual(meter.debit(BINDING, GENERATION).total_nano, LIMIT_NANO)
        self.client.key_info.side_effect = [snapshot(LIMIT_NANO)]
        with self.assertRaisesRegex(MeterError, "^key_exhausted$"):
            self.make_meter().before(BINDING)

    def test_unverified_key_shape_cap_reset_byok_and_identity(self):
        for change, reason in (
            ({"error": {}}, "key_shape"),
            ({"label": "other"}, "key_identity"),
            ({"limit": None}, "key_limit"),
            ({"limit": usd(LIMIT_NANO + 1)}, "key_limit"),
            ({"limit_reset": "daily"}, "key_reset"),
            ({"is_management_key": True}, "key_type"),
            ({"is_provisioning_key": True}, "key_type"),
            ({"disabled": True}, "key_type"),
            ({"include_byok_in_limit": 0}, "key_byok"),
            ({"byok_usage_weekly": usd(1)}, "key_byok"),
            ({"byok_usage_daily": None}, "key_byok"),
            ({"usage": False}, "key_usage"),
            ({"usage": 0.0}, "key_usage"),
            ({"limit_remaining": usd(LIMIT_NANO - 1)}, "key_discrepancy"),
            ({"limit_remaining": Decimal("0.029999999999999998")}, "key_remaining"),
        ):
            with self.subTest(change=change):
                self.client.key_info.return_value = snapshot(**change)
                with self.assertRaisesRegex(MeterError, f"^{reason}$"):
                    self.make_meter().before(BINDING)

        no_reset = snapshot()
        del no_reset["limit_reset"]
        self.client.key_info.return_value = no_reset
        with self.assertRaisesRegex(MeterError, "^key_reset$"):
            self.make_meter().before(BINDING)

        self.client.key_info.return_value = snapshot()
        self.client.matches_key_label.return_value = False
        with self.assertRaisesRegex(MeterError, "^key_identity$"):
            self.make_meter().before(BINDING)
        self.authority.debit.assert_not_called()

    def test_scope_must_be_dedicated_exclusive_and_independently_bound(self):
        for changed in (
            replace(self.scope, exclusive=False),
            replace(self.scope, dedicated=False),
            replace(self.scope, no_byok=False),
            replace(self.scope, hard_limit_nano=LIMIT_NANO + 1),
            replace(self.scope, binding_sha256="e" * 64),
            replace(self.scope, window_sha256="invalid"),
        ):
            with self.subTest(scope=changed):
                self.authority.scope.return_value = changed
                with self.assertRaisesRegex(MeterError, "^scope_unverified$"):
                    self.make_meter().before(BINDING)
        self.client.key_info.assert_not_called()

    def test_revoked_or_changed_scope_prevents_a_receipt(self):
        self.client.key_info.side_effect = [snapshot(), snapshot(COST_NANO)]
        self.authority.scope.side_effect = [
            self.scope,
            self.scope,
            self.scope,
            replace(self.scope, window_sha256="e" * 64),
        ]
        meter = self.make_meter()
        meter.before(BINDING)
        with self.assertRaisesRegex(MeterError, "^scope_changed$"):
            meter.debit(BINDING, GENERATION)

    def test_delay_polls_reads_only_until_both_sources_agree(self):
        self.client.key_info.side_effect = [
            snapshot(),
            snapshot(),
            snapshot(COST_NANO),
            snapshot(COST_NANO),
        ]
        self.authority.debit.side_effect = [None, None, self.record]
        meter = self.make_meter()
        meter.before(BINDING)
        self.assertEqual(meter.debit(BINDING, GENERATION).debit_sha256, DEBIT)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.client.key_info.call_count, 4)
        self.assertEqual(
            self.authority.debit.call_args_list, [call(BINDING, WINDOW, GENERATION)] * 3
        )

    def test_aggregate_increase_alone_never_becomes_a_per_generation_receipt(self):
        self.client.key_info.side_effect = [snapshot()] + [snapshot(COST_NANO)] * 4
        self.authority.debit.return_value = None
        meter = self.make_meter()
        meter.before(BINDING)
        with self.assertRaisesRegex(MeterError, "^debit_missing$"):
            meter.debit(BINDING, GENERATION)
        self.assertEqual(self.client.key_info.call_count, 5)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2), call(4)])
        self.assertEqual(self.authority.debit.call_count, 4)
        with self.assertRaisesRegex(MeterError, "^opening_required$"):
            meter.debit(BINDING, GENERATION)

    def test_unchanged_key_with_known_debit_is_unconfirmed_after_bounded_wait(self):
        self.client.key_info.return_value = snapshot()
        meter = self.make_meter()
        meter.before(BINDING)
        with self.assertRaisesRegex(MeterError, "^debit_pending$"):
            meter.debit(BINDING, GENERATION)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2), call(4)])

    def test_contradictory_key_or_debit_never_retries_or_returns_evidence(self):
        for before, after, reason in (
            (
                snapshot(),
                snapshot(COST_NANO, limit_remaining=usd(LIMIT_NANO)),
                "key_discrepancy",
            ),
            (snapshot(COST_NANO), snapshot(), "key_discrepancy"),
            (snapshot(), snapshot(COST_NANO + 1), "debit_discrepancy"),
            (snapshot(), snapshot(COST_NANO, byok_usage=usd(1)), "key_byok"),
            (snapshot(), snapshot(COST_NANO, limit=usd(LIMIT_NANO + 1)), "key_limit"),
        ):
            with self.subTest(reason=reason):
                self.client.key_info.side_effect = [before, after]
                meter = self.make_meter()
                meter.before(BINDING)
                with self.assertRaisesRegex(MeterError, f"^{reason}$"):
                    meter.debit(BINDING, GENERATION)
                with self.assertRaisesRegex(MeterError, "^opening_required$"):
                    meter.debit(BINDING, GENERATION)
        self.sleep.assert_not_called()

    def test_changed_positive_snapshot_or_disappearing_debit_is_a_discrepancy(self):
        for after, records, reason in (
            ([snapshot(1), snapshot(COST_NANO)], [None, self.record], "meter_changed"),
            ([snapshot(), snapshot(COST_NANO)], [self.record, None], "debit_changed"),
        ):
            with self.subTest(reason=reason):
                self.client.key_info.side_effect = [snapshot(), *after]
                self.authority.debit.side_effect = records
                meter = self.make_meter()
                meter.before(BINDING)
                with self.assertRaisesRegex(MeterError, f"^{reason}$"):
                    meter.debit(BINDING, GENERATION)

    def test_independent_record_must_bind_window_key_generation_and_real_debit(self):
        for record in (
            replace(self.record, generation_sha256="e" * 64),
            replace(self.record, window_sha256="e" * 64),
            replace(self.record, binding_sha256="e" * 64),
            replace(self.record, debit_sha256=GENERATION),
            replace(self.record, debit_sha256=""),
            replace(self.record, amount_nano=True),
            replace(self.record, is_byok=None),
            replace(self.record, is_byok=True),
        ):
            with self.subTest(record=record):
                self.client.key_info.side_effect = [snapshot(), snapshot(COST_NANO)]
                self.authority.debit.return_value = record
                meter = self.make_meter()
                meter.before(BINDING)
                with self.assertRaisesRegex(MeterError, "^debit_unverified$"):
                    meter.debit(BINDING, GENERATION)
        self.sleep.assert_not_called()

    def test_reader_errors_are_sanitized_and_do_not_retry(self):
        self.client.key_info.side_effect = [
            snapshot(),
            RuntimeError("upstream body and label"),
        ]
        meter = self.make_meter()
        meter.before(BINDING)
        with self.assertRaisesRegex(MeterError, "^key_unavailable$") as captured:
            meter.debit(BINDING, GENERATION)
        self.assertTrue(captured.exception.__suppress_context__)
        self.assertNotIn("label", str(captured.exception))
        self.sleep.assert_not_called()
        self.authority.debit.assert_not_called()

    def test_admission_settles_only_on_matching_independent_evidence(self):
        model = "deepseek/deepseek-v4.1-flash"
        gen_id = "gen-offline-meter-admission"
        generation = sha256(gen_id.encode()).hexdigest()
        reply = {"object": "chat.completion", "model": model, "id": gen_id}
        evidence = {
            "model": model,
            "outcome": "verified",
            "charge_state": "verified_generation",
            "generation_id_sha256": generation,
            "post_calls": 1,
            "provider_attempt_count": 1,
            "provider_attempt_verified": True,
            "no_byok": True,
            "complete_json": True,
            "complete_chat": True,
            "stream_requested": False,
            "provider_streamed": False,
            "chat_cost_usd": "0.00000146",
            "generation_cost_usd": "0.00000146",
            "expected_cost_usd": "0.00000146",
        }
        body = {
            "model": model,
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "offline"}],
        }
        with tempfile.TemporaryDirectory(prefix="tp-meter-") as folder:
            for scenario, expected_state in (
                ("exact", "settled"),
                ("discrepancy", "unknown"),
            ):
                path = Path(folder) / f"{scenario}.sqlite"
                ledger = admission.Admission(path)
                binding = ledger.register(
                    "offline-meter-binding",
                    daily_nano=LIMIT_NANO,
                    lifetime_nano=LIMIT_NANO,
                )
                self.authority.scope.return_value = replace(
                    self.scope, binding_sha256=binding
                )
                self.authority.debit.return_value = replace(
                    self.record,
                    binding_sha256=binding,
                    generation_sha256=generation,
                    amount_nano=COST_NANO + (scenario == "adapter_debit_mismatch"),
                )
                after = snapshot(COST_NANO if scenario == "exact" else COST_NANO + 1)
                self.client.key_info.side_effect = [snapshot(), after]
                with patch.object(
                    admission.adapter,
                    "execute",
                    return_value=admission.adapter.Result(reply, evidence),
                ) as execute:
                    result = ledger.run(
                        "offline-meter-binding",
                        f"offline-test-logical-{scenario}",
                        body,
                        object(),
                        endpoint_id="ep-offline",
                        meter=self.make_meter(binding),
                    )
                execute.assert_called_once()
                self.assertEqual(result.state, expected_state)
                if scenario == "exact":
                    self.assertEqual(result.reply, reply)
                    self.assertEqual(
                        ledger.budget("offline-meter-binding")["confirmed_nano"],
                        COST_NANO,
                    )
                else:
                    self.assertIsNone(result.reply)
                    budget = ledger.budget("offline-meter-binding")
                    self.assertEqual(budget["confirmed_nano"], 0)
                    self.assertGreater(budget["reserved_nano"], 0)
            self.assertLess(
                sum(p.stat().st_size for p in Path(folder).iterdir()), 1024 * 1024
            )


if __name__ == "__main__":
    unittest.main()
