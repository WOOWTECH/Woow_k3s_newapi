"""Offline tests with synthetic receipt data and temporary SQLite ledgers."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_direct_budget as ledger
from token_plan_direct_audit import DirectAuditError, ResponseEvidence, SpendEntry

KEY_DIGEST = "a" * 64
OPUS = "woowtech-ai-claude-opus-5-5"
SONNET = "woowtech-ai-claude-sonnet-5-5"
DAY = "2026-12-17"


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def receipt(index, cost=20, *, model=OPUS):
    return ResponseEvidence(
        request_id_sha256=digest(f"upstream-request-{index}"),
        model=model,
        provider="anthropic",
        deployment_id_sha256=digest(f"deployment:{model}"),
        input_tokens=11,
        output_tokens=7,
        cost_nano=cost,
        non_billed=cost == 0,
        full_json=True,
        stream=False,
        retries=0,
        fallbacks=0,
        cache_hit=False,
    )


def spend(evidence):
    return SpendEntry(
        request_id_sha256=evidence.request_id_sha256,
        model=evidence.model,
        provider=evidence.provider,
        deployment_id_sha256=evidence.deployment_id_sha256,
        input_tokens=evidence.input_tokens,
        output_tokens=evidence.output_tokens,
        cost_nano=evidence.cost_nano,
    )


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "direct.sqlite"
        self.db = ledger.Budget.create(self.path, KEY_DIGEST, 100, 200)
        self.day = self.enterContext(patch.object(ledger, "_utc_day", return_value=DAY))

    def reopen(self):
        return ledger.Budget(self.path, KEY_DIGEST, 100, 200)

    def test_create_and_reopen_pins_key_and_limits(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            ledger.Budget.create(self.path, KEY_DIGEST, 100, 200)
        for binding in (
            ("b" * 64, 100, 200),
            (KEY_DIGEST, 99, 200),
            (KEY_DIGEST, 100, 201),
        ):
            with (
                self.subTest(binding=binding),
                self.assertRaisesRegex(ValueError, "^budget_binding$"),
            ):
                ledger.Budget(self.path, *binding)
        self.assertEqual(
            self.reopen().report(),
            {
                "requests": 0,
                "pending": 0,
                "verified": 0,
                "reconciled": 0,
                "cost_nano": 0,
                "held_nano": 0,
                "lifetime_used_nano": 0,
                "daily_used_nano": 0,
                "utc_day": DAY,
                "daily_nano": 100,
                "lifetime_nano": 200,
            },
        )
        self.assertEqual(self.db.ordered_costs(), [])
        missing = self.directory / "missing.sqlite"
        with self.assertRaises(FileNotFoundError):
            ledger.Budget(missing, KEY_DIGEST, 100, 200)
        self.assertFalse(missing.exists())

    def test_uninitialized_public_linked_or_replaced_files_fail_closed(self):
        blank = self.directory / "blank"
        blank.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "^budget_schema$"):
            ledger.Budget(blank, KEY_DIGEST, 100, 200)
        sym = self.directory / "sym"
        sym.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, "^budget_private_file$"):
            ledger.Budget(sym, KEY_DIGEST, 100, 200)
        hard = self.directory / "hard"
        os.link(self.path, hard)
        with self.assertRaisesRegex(ValueError, "^budget_private_file$"):
            self.db.report()
        hard.unlink()
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "^budget_private_file$"):
            self.reopen()
        self.path.chmod(0o600)
        replacement = self.directory / "replacement.sqlite"
        ledger.Budget.create(replacement, KEY_DIGEST, 100, 200)
        replacement.replace(self.path)
        with self.assertRaisesRegex(ValueError, "^budget_file_changed$"):
            self.db.reserve("request-1", OPUS, 10)

    def test_strict_config_and_reservation_inputs(self):
        path = self.directory / "invalid.sqlite"
        for binding in (
            ("A" * 64, 100, 200),
            (KEY_DIGEST, False, 200),
            (KEY_DIGEST, 0, 200),
            (KEY_DIGEST, 201, 200),
            (KEY_DIGEST, 100, 2**63),
        ):
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                ledger.Budget.create(path, *binding)
        self.assertFalse(path.exists())
        for args in (
            ("", OPUS, 1),
            (None, OPUS, 1),
            ("\ud800", OPUS, 1),
            ("request", "another-model", 1),
            ("request", [], 1),
            ("request", SONNET, True),
            ("request", SONNET, 0),
            ("request", SONNET, 2**63),
            ("request", SONNET, 1.0),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.db.reserve(*args)
        self.assertEqual(self.db.report()["requests"], 0)
        self.assertIs(self.db.reserve("sonnet-request", SONNET, 1), True)

    def test_concurrent_writers_get_exactly_one_dispatch(self):
        barrier = Barrier(3, timeout=10)

        def attempt(request):
            db = self.reopen()
            barrier.wait()
            try:
                return db.reserve(request, OPUS, 90)
            except ledger.BudgetError as error:
                return str(error)

        with ThreadPoolExecutor(max_workers=3) as pool:
            outcomes = list(pool.map(attempt, ("a", "a", "b")))
        self.assertEqual(outcomes.count(True), 1)
        self.assertTrue(
            all(
                value in (True, "budget_pending", "budget_duplicate_request")
                for value in outcomes
            )
        )
        self.assertEqual(self.db.report()["held_nano"], 90)
        self.assertEqual(self.db.report()["pending"], 1)

    def test_process_exit_preserves_pending_hold_and_blocks_retry(self):
        child = """
import os
import sys
from token_plan_direct_budget import Budget
db = Budget(sys.argv[1], 'a' * 64, 100, 200)
assert db.reserve('crashed-request', 'woowtech-ai-claude-opus-5-5', 90)
os._exit(17)
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", child, str(self.path)],
            env={**os.environ, "PYTHONPATH": str(Path(ledger.__file__).parent)},
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(completed.returncode, 17, completed.stderr.decode())
        db = self.reopen()
        self.assertEqual(db.report()["held_nano"], 90)
        self.assertEqual(db.report()["pending"], 1)
        with self.assertRaisesRegex(ValueError, "^budget_duplicate_request$"):
            db.reserve("crashed-request", OPUS, 90)
        with self.assertRaisesRegex(ValueError, "^budget_pending$"):
            db.reserve("new-request", OPUS, 1)
        with self.assertRaisesRegex(ValueError, "^budget_pending$"):
            db.reconcile([], "0")
        with self.assertRaisesRegex(ValueError, "^budget_pending$"):
            db.ordered_costs()

    def test_limits_hold_until_reconcile_and_charge_the_reservation_day(self):
        self.db.reserve("first", OPUS, 100)
        first = receipt(1)
        self.db.record("first", first)
        held = self.db.report()
        self.assertEqual(
            (held["cost_nano"], held["verified"], held["pending"]), (20, 1, 0)
        )
        self.assertEqual(
            (held["daily_used_nano"], held["lifetime_used_nano"]), (100, 100)
        )
        self.day.return_value = "2026-12-18"
        with self.assertRaisesRegex(ValueError, "^budget_daily$"):
            self.db.reserve("second", SONNET, 1)
        result = self.db.reconcile([spend(first)], "0.000000020")
        self.assertEqual(result["held_nano"], 0)
        self.assertEqual(result["daily_used_nano"], 0)
        self.assertEqual(result["lifetime_used_nano"], 20)
        self.assertIs(result["independent_supplier_posting"], False)
        self.assertEqual(result["unknown_stream_flag"], 1)
        self.db.reserve("second", SONNET, 100)
        second = receipt(2, cost=80, model=SONNET)
        self.db.record("second", second)
        self.db.reconcile([spend(second), spend(first)], "0.000000100")
        self.day.return_value = "2026-12-19"
        with self.assertRaisesRegex(ValueError, "^budget_daily$"):
            self.db.reserve("third", OPUS, 101)
        self.db.reserve("third", OPUS, 100)
        third = receipt(3, cost=100)
        self.db.record("third", third)
        self.db.reconcile([spend(first), spend(second), spend(third)], "0.000000200")
        self.day.return_value = "2026-12-20"
        with self.assertRaisesRegex(ValueError, "^budget_lifetime$"):
            self.db.reserve("fourth", OPUS, 1)

    def test_reconciled_cost_counts_on_same_day_and_clock_rollback_blocks(self):
        self.db.reserve("first", OPUS, 100)
        first = receipt(1)
        self.db.record("first", first)
        result = self.db.reconcile([spend(first)], "0.000000020")
        self.assertEqual(result["daily_used_nano"], 20)
        with self.assertRaisesRegex(ValueError, "^budget_daily$"):
            self.db.reserve("second", OPUS, 81)
        self.day.return_value = "2026-12-16"
        with self.assertRaisesRegex(ValueError, "^budget_clock$"):
            self.db.reserve("second", OPUS, 1)

    def test_receipt_validation_does_not_clear_hold_or_pending(self):
        first = receipt(1)
        with self.assertRaisesRegex(ValueError, "^budget_reservation$"):
            self.db.record("first", first)
        self.db.reserve("first", OPUS, 30)
        for invalid in (
            {},
            replace(first, model=SONNET),
            replace(first, provider="openrouter"),
            replace(first, request_id_sha256="raw-request"),
            replace(first, deployment_id_sha256="raw-deployment"),
            replace(first, input_tokens=True),
            replace(first, output_tokens=2**63),
            replace(first, cost_nano=31),
            replace(first, cost_nano=20.0),
            replace(first, cost_nano=0),
            replace(first, non_billed=True),
            replace(first, full_json=False),
            replace(first, stream=None),
            replace(first, retries=False),
            replace(first, retries=1),
            replace(first, fallbacks=1),
            replace(first, cache_hit=True),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.db.record("first", invalid)
        reopened = self.reopen()
        self.assertEqual(reopened.report()["pending"], 1)
        self.assertEqual(reopened.report()["held_nano"], 30)
        reopened.record("first", first)
        self.assertEqual(self.db.ordered_costs(), [20])

    def test_receipts_are_immutable_and_response_digests_are_unique(self):
        self.db.reserve("first", OPUS, 40)
        first = receipt(1)
        self.db.record("first", first)
        self.reopen().record("first", first)
        for conflict in (
            replace(first, cache_hit=None),
            replace(first, output_tokens=17),
            receipt(2),
        ):
            with self.assertRaisesRegex(ValueError, "^budget_response_conflict$"):
                self.db.record("first", conflict)
        self.db.reserve("second", OPUS, 40)
        with self.assertRaisesRegex(ValueError, "^budget_duplicate_response$"):
            self.db.record("second", first)
        self.assertEqual(self.reopen().report()["pending"], 1)
        with self.assertRaisesRegex(ValueError, "^budget_pending$"):
            self.db.reconcile([spend(first)], "0.000000020")
        self.db.record("second", receipt(2))
        self.assertEqual(self.reopen().ordered_costs(), [20, 20])

    def test_full_reconciliation_is_atomic_and_revalidates_previous_history(self):
        self.db.reserve("first", OPUS, 40)
        first = receipt(1)
        self.db.record("first", first)
        self.db.reconcile([spend(first)], "0.000000020")
        self.db.reserve("second", OPUS, 50)
        second = receipt(2, cost=30)
        self.db.record("second", second)
        before = self.reopen().report()
        for rows, balance in (
            ([spend(second)], "0.000000030"),
            ([spend(first), spend(first)], "0.000000050"),
            ([spend(first), spend(second), spend(receipt(3))], "0.000000070"),
            ([spend(first), spend(second)], "0.000000020"),
            ([spend(first), spend(second)], "0.0000000501"),
            ([replace(spend(first), provider="other"), spend(second)], "0.000000050"),
            ([spend(first), replace(spend(second), stream=True)], "0.000000050"),
        ):
            with (
                self.subTest(entries=len(rows), balance=balance),
                self.assertRaises(DirectAuditError),
            ):
                self.db.reconcile(rows, balance)
            self.assertEqual(self.reopen().report(), before)
        after = self.db.reconcile([spend(second), spend(first)], "0.000000050")
        self.assertEqual(
            (after["reconciled"], after["held_nano"], after["cost_nano"]), (2, 0, 50)
        )
        self.assertEqual(self.reopen().report()["lifetime_used_nano"], 50)
        self.assertEqual(
            self.db.reconcile([spend(first), spend(second)], "0.000000050"), after
        )

    def test_zero_cost_and_binary64_counter_replay_across_reopen(self):
        for index, cost in enumerate((0, 1, 2, 3)):
            self.db.reserve(f"local-{index}", OPUS, 20)
            self.db.record(f"local-{index}", receipt(index, cost=cost))
            if index == 0:
                result = self.db.reconcile([spend(receipt(0, cost=0))], "0")
                self.assertEqual((result["held_nano"], result["cost_nano"]), (0, 0))
        db = self.reopen()
        self.assertEqual(db.ordered_costs(), [0, 1, 2, 3])
        entries = [spend(receipt(index, cost=index)) for index in reversed(range(4))]
        result = db.reconcile(entries, "6.000000000000001e-9")
        self.assertEqual(
            (result["reconciled"], result["held_nano"], result["cost_nano"]), (4, 0, 6)
        )

    def test_stores_digests_and_reports_no_identifiers(self):
        local = "local-id-which-must-not-be-stored"
        self.db.reserve(local, OPUS, 40)
        first = receipt(1)
        self.db.record(local, first)
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                "SELECT request_digest, response_digest, deployment_digest FROM requests"
            ).fetchone()
        self.assertEqual(
            row, (digest(local), first.request_id_sha256, first.deployment_id_sha256)
        )
        written = self.path.read_bytes()
        self.assertNotIn(local.encode(), written)
        self.assertNotIn(b"upstream-request-1", written)
        for value in (KEY_DIGEST, *row, local):
            self.assertNotIn(value, str(self.db.report()))


if __name__ == "__main__":
    unittest.main()
