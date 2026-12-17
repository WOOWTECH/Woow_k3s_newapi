"""Synthetic offline tests for the LiteLLM-native audit contract."""

import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from token_plan_direct_audit import (
    DirectAuditError,
    ResponseEvidence,
    SpendEntry,
    reconcile_native_spend,
)


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def response(number, cost_nano):
    return ResponseEvidence(
        request_id_sha256=digest(f"native-response-{number}"),
        model="example-model",
        provider="anthropic",
        deployment_id_sha256=digest("native-deployment"),
        input_tokens=11,
        output_tokens=7,
        cost_nano=cost_nano,
        non_billed=cost_nano == 0,
        full_json=True,
        stream=False,
        retries=0,
        fallbacks=0,
    )


def entry(evidence, **flags):
    return SpendEntry(
        request_id_sha256=evidence.request_id_sha256,
        model=evidence.model,
        provider=evidence.provider,
        deployment_id_sha256=evidence.deployment_id_sha256,
        input_tokens=evidence.input_tokens,
        output_tokens=evidence.output_tokens,
        cost_nano=evidence.cost_nano,
        **flags,
    )


class NativeSpendTests(unittest.TestCase):
    def setUp(self):
        self.response = response(1, 1860)
        self.entry = entry(self.response, stream=False, cache_hit=False)

    def audit(self, responses=None, rows=None, **balance):
        return reconcile_native_spend(
            (self.response,) if responses is None else responses,
            (self.entry,) if rows is None else rows,
            **({"before_nano": 0, "after_nano": 1860} | balance),
        )

    def test_matches_by_digest_with_unordered_rows_and_reports_unknown_flags(self):
        second = response(2, 2160)
        report = self.audit(
            (self.response, second),
            (entry(second), self.entry),
            after_nano=4020,
        )
        self.assertEqual(
            report,
            {
                "requests": 2,
                "internal_nano": 4020,
                "unknown_stream_flag": 1,
                "unknown_proxy_cache": 1,
                "independent_supplier_posting": False,
            },
        )

    def test_explicit_null_spend_flags_are_unknown(self):
        report = self.audit(rows=(entry(self.response, stream=None, cache_hit=None),))
        self.assertEqual(report["unknown_stream_flag"], 1)
        self.assertEqual(report["unknown_proxy_cache"], 1)

    def test_response_evidence_is_frozen_and_invalid_ids_are_redacted(self):
        with self.assertRaises(FrozenInstanceError):
            self.response.cost_nano = 0
        raw = "native-response-1"
        bad = replace(self.response, request_id_sha256=raw)
        with self.assertRaisesRegex(DirectAuditError, "^request_digest$"):
            self.audit((bad,))
        with self.assertRaisesRegex(DirectAuditError, "^request_digest$"):
            self.audit(rows=(replace(self.entry, request_id_sha256=raw),))
        self.assertNotIn(raw, repr(bad))

    def test_exact_route_and_usage_required(self):
        for updates, code in (
            ({"model": "another-model"}, "route_mismatch"),
            ({"provider": "openai"}, "route_mismatch"),
            ({"deployment_id_sha256": digest("another-deployment")}, "route_mismatch"),
            ({"deployment_id_sha256": "raw-deployment"}, "native_route"),
            ({"input_tokens": 12}, "usage_mismatch"),
            ({"output_tokens": 6}, "usage_mismatch"),
            ({"input_tokens": True}, "usage"),
            ({"output_tokens": -1}, "usage"),
        ):
            with (
                self.subTest(updates=updates),
                self.assertRaisesRegex(DirectAuditError, f"^{code}$"),
            ):
                self.audit(rows=(replace(self.entry, **updates),))

    def test_explicit_openrouter_identity_fails_even_if_matched(self):
        for updates in (
            {"model": "OPENROUTER/example-model"},
            {"provider": "openrouter"},
        ):
            with (
                self.subTest(updates=updates),
                self.assertRaisesRegex(DirectAuditError, "^native_route$"),
            ):
                receipt = replace(self.response, **updates)
                self.audit((receipt,), (entry(receipt),))

    def test_rejects_empty_missing_extra_or_duplicate_rows(self):
        second = response(2, 2160)
        unexpected = entry(response(3, 2160))
        for evidence, rows, code in (
            ((), (), "batch"),
            ((self.response, second), (self.entry,), "batch"),
            ((self.response,), (self.entry, unexpected), "batch"),
            (
                (self.response, self.response),
                (self.entry, unexpected),
                "duplicate_response",
            ),
            (
                (self.response, second),
                (self.entry, unexpected),
                "unexpected_or_duplicate_spend",
            ),
            (
                (self.response, second),
                (self.entry, self.entry),
                "unexpected_or_duplicate_spend",
            ),
        ):
            with (
                self.subTest(code=code),
                self.assertRaisesRegex(DirectAuditError, code),
            ):
                self.audit(evidence, rows)

    def test_exact_individual_charges_even_when_the_batch_total_matches(self):
        second = response(2, 2160)
        rows = (
            replace(self.entry, cost_nano=1859),
            replace(entry(second), cost_nano=2161),
        )
        with self.assertRaisesRegex(DirectAuditError, "^charge_mismatch$"):
            self.audit((self.response, second), rows, after_nano=4020)
        for amount in (True, 1860.0, Decimal(1860), "1860", None, -1):
            with self.subTest(amount=amount):
                with self.assertRaisesRegex(DirectAuditError, "^charge$"):
                    self.audit(rows=(replace(self.entry, cost_nano=amount),))
                with self.assertRaisesRegex(DirectAuditError, "^charge$"):
                    self.audit((replace(self.response, cost_nano=amount),))

    def test_zero_charges_require_explicit_non_billed_pricing(self):
        free = response(2, 0)
        self.assertEqual(
            self.audit((free,), (entry(free),), after_nano=0)["internal_nano"], 0
        )
        self.assertEqual(
            self.audit((free, self.response), (self.entry, entry(free)))[
                "internal_nano"
            ],
            1860,
        )
        for evidence in (
            replace(free, non_billed=False),
            replace(free, non_billed=None),
            replace(free, non_billed=1),
            replace(self.response, non_billed=True),
        ):
            with (
                self.subTest(flag=evidence.non_billed),
                self.assertRaisesRegex(DirectAuditError, "^pricing$"),
            ):
                self.audit((evidence,), (entry(evidence),))

    def test_full_nonstream_response_with_zero_retries_and_fallbacks_required(self):
        for updates in (
            {"full_json": False},
            {"full_json": "true"},
            {"stream": None},
            {"stream": True},
            {"stream": 0},
            {"retries": 1},
            {"retries": False},
            {"fallbacks": 1},
            {"fallbacks": "0"},
        ):
            with (
                self.subTest(updates=updates),
                self.assertRaisesRegex(DirectAuditError, "^response_transport$"),
            ):
                self.audit((replace(self.response, **updates),))

    def test_rejects_proxy_hits_and_conflicting_mcp_flags(self):
        for value in (True, 0, "False", "None"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(DirectAuditError, "^proxy_cache$"):
                    self.audit((replace(self.response, cache_hit=value),))
                with self.assertRaisesRegex(DirectAuditError, "^proxy_cache$"):
                    self.audit(rows=(replace(self.entry, cache_hit=value),))
                with self.assertRaisesRegex(DirectAuditError, "^spend_stream$"):
                    self.audit(rows=(replace(self.entry, stream=value),))

    def test_requires_zero_initial_and_one_exact_final_balance(self):
        for balance, code in (
            ({"before_nano": False}, "before_balance"),
            ({"before_nano": 1, "after_nano": 1861}, "before_balance"),
            ({"after_nano": 1859}, "after_balance"),
            ({"after_nano": 1860.0}, "after_balance"),
            ({"after_nano": None}, "after_balance"),
            ({"after_spend_usd": "0.000001860"}, "after_balance"),
        ):
            with (
                self.subTest(balance=balance),
                self.assertRaisesRegex(DirectAuditError, f"^{code}$"),
            ):
                self.audit(**balance)
        report = self.audit(after_nano=None, after_spend_usd=Decimal("0.000001860"))
        self.assertEqual(report["internal_nano"], 1860)

    def test_only_complete_ordered_bounded_binary64_replay_is_accepted(self):
        evidence = tuple(response(i, n) for i, n in enumerate((1860, 6500, 64680)))
        rows = tuple(map(entry, reversed(evidence)))
        tail = "0.00007303999999999999"
        report = self.audit(evidence, rows, after_nano=None, after_spend_usd=tail)
        self.assertEqual(report["internal_nano"], 73040)
        for observed in (
            "0.00007304000000000001",
            "0.00000836",
            float(tail),
            "0.0000730401",
        ):
            with (
                self.subTest(observed=observed),
                self.assertRaisesRegex(DirectAuditError, "^after_balance$"),
            ):
                self.audit(evidence, rows, after_nano=None, after_spend_usd=observed)

        ordered = tuple(response(i, n) for i, n in enumerate((1, 2, 3)))
        ordered_rows = tuple(map(entry, ordered))
        balance = {"after_nano": None, "after_spend_usd": "6.000000000000001e-9"}
        self.audit(ordered, ordered_rows, **balance)
        with self.assertRaisesRegex(DirectAuditError, "^after_balance$"):
            self.audit(ordered[::-1], ordered_rows, **balance)

        prefix = tuple(response(i, n) for i, n in enumerate((1860, 2160, 400)))
        with self.assertRaisesRegex(DirectAuditError, "^after_balance$"):
            self.audit(
                prefix,
                tuple(map(entry, prefix)),
                after_nano=None,
                after_spend_usd="0.0000040200000000000005",
            )

        over_limit = (response(3, 100_000_000),) + evidence
        over_rows = tuple(map(entry, over_limit))
        self.audit(over_limit, over_rows, after_nano=100_073_040)
        with self.assertRaisesRegex(DirectAuditError, "^after_balance$"):
            self.audit(
                over_limit,
                over_rows,
                after_nano=None,
                after_spend_usd="0.10007304000000002",
            )


if __name__ == "__main__":
    unittest.main()
