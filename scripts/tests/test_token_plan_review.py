"""Exercise public CLI behavior with synthetic evidence and no service calls."""

import contextlib
import io
import json
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "token_plan_review.py"
FIXTURES = HERE / "token_plan_fixtures"
ARGS = ["example-plan", "example-relay", "example-evidence"]


class TestTokenPlanReview(unittest.TestCase):
    def setUp(self):
        self.inputs = {
            name: json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
            for name in ARGS
        }
        self.plan = self.inputs["example-plan"]
        self.relay = self.inputs["example-relay"]
        self.evidence = self.inputs["example-evidence"]

    def run_cli(self, *, raw=None, args=ARGS):
        def open_input(path, mode):
            self.assertEqual(mode, "rb")
            if raw is not None and path.name in raw:
                return io.BytesIO(raw[path.name])
            return io.BytesIO(json.dumps(self.inputs[path.name]).encode())

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(Path, "open", open_input),
            patch.object(sys, "argv", [str(SCRIPT), *args]),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as caught,
        ):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        self.assertEqual(stderr.getvalue(), "")
        return caught.exception.code, json.loads(stdout.getvalue()), stdout.getvalue()

    def test_public_fixtures_run_by_file_path(self):
        run = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                *(str(FIXTURES / f"{name}.json") for name in ARGS),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["matched"], 4)
        self.assertEqual(report["environment"], "staging")
        self.assertFalse(report["changes_made"])
        self.assertFalse(report["billing_verified"])
        self.assertEqual(
            [row["ledger_issue"] for row in report["rows"]],
            [
                "unresolved_with_debit",
                "unresolved_without_debit",
                "amount_mismatch",
                "amount_mismatch",
                None,
            ],
        )
        for row, ceiling, floor in [
            (report["rows"][2], 241, 240),
            (report["rows"][3], 397, 396),
        ]:
            self.assertEqual(
                row["rounding"],
                {
                    "plan_ceiling_quota": ceiling,
                    "relay_floor_quota": floor,
                    "remainder_millionths": 240000,
                },
            )
            self.assertEqual(row["decision"], "manual_review")
            self.assertIn("supplier_evidence_missing", row["gaps"])
        for row in self.plan["rows"]:
            self.assertNotIn(row["provider_request_digest"], run.stdout)
            self.assertNotIn(row["model"], run.stdout)

    def test_missing_and_unpaired_receipts_keep_402_in_review(self):
        self.plan["rows"][0]["provider_request_digest"] = None
        self.evidence["cases"].pop(0)
        self.evidence["cases"][0].update(
            delivery="not_delivered", supplier="no_execution_no_charge"
        )
        code, report, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(report["rows"][0]["ledger_issue"], "missing_digest")
        self.assertIn("request_digest_missing", report["rows"][0]["gaps"])
        self.assertEqual(report["unpaired_relay_rows"], [4])
        self.assertEqual(report["rows"][1]["decision"], "manual_review")
        self.assertIn("incomplete_ledger_window", report["rows"][1]["gaps"])

    def test_incomplete_window_blocks_all_recommendations(self):
        alias, decline, success = self.evidence["cases"][:3]
        alias.update(
            consent="verified", delivery="not_delivered", supplier="debit_verified"
        )
        decline.update(
            consent="verified",
            delivery="not_delivered",
            supplier="no_execution_no_charge",
        )
        success.update(
            consent="verified", delivery="delivered", supplier="debit_verified"
        )
        self.relay["rows"].append(
            dict(self.relay["rows"][0], provider_request_digest="e" * 64)
        )
        code, report, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertTrue(all(r["decision"] == "manual_review" for r in report["rows"]))

    def test_duplicate_receipt_either_side_blocks(self):
        for export in (self.plan, self.relay):
            with self.subTest(export=export is self.plan):
                export["rows"].append(export["rows"][0].copy())
                code, report, _ = self.run_cli()
                self.assertEqual((code, report["reason"]), (2, "duplicate_digest"))
                export["rows"].pop()

    def test_invalid_inputs_report_fixed_codes_without_values(self):
        synthetic_value = "synthetic-sensitive-placeholder"
        row = self.plan["rows"][0]
        row["authorization"] = synthetic_value
        code, report, stdout = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "invalid_row"))
        self.assertNotIn(synthetic_value, stdout)
        del row["authorization"]
        for name, value, expected in [
            ("model", synthetic_value, "model_not_sanitized"),
            ("provider_request_digest", synthetic_value, "invalid_digest"),
            ("actual_quota", False, "invalid_quota"),
            ("state", ["unknown"], "invalid_state"),
        ]:
            with self.subTest(name=name):
                original = row[name]
                row[name] = value
                code, report, stdout = self.run_cli()
                self.assertEqual((code, report["reason"]), (2, expected))
                self.assertNotIn(synthetic_value, stdout)
                row[name] = original
        code, report, stdout = self.run_cli(raw={"example-plan": b'{"x":1,"x":2}'})
        self.assertEqual((code, report["reason"]), (2, "duplicate_json_key"))
        self.assertNotIn("example-plan", stdout)

    def test_production_label_is_preserved_and_mixed_labels_are_rejected(self):
        self.plan["environment"] = "production"
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "environment_mismatch"))
        self.relay["environment"] = "production"
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "evidence_scope_mismatch"))
        self.evidence["environment"] = "production"
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["environment"]), (1, "production"))
        self.assertTrue(report["advisory_only"])

    def test_alias_and_decline_require_distinct_supplier_evidence(self):
        alias, decline = self.evidence["cases"][:2]
        alias["delivery"] = decline["delivery"] = "not_delivered"
        _, report, _ = self.run_cli()
        self.assertEqual(
            [row["decision"] for row in report["rows"][:2]], ["manual_review"] * 2
        )
        alias["supplier"] = "debit_verified"
        decline["supplier"] = "no_execution_no_charge"
        alias["consent"] = decline["consent"] = "unknown"
        _, report, _ = self.run_cli()
        self.assertEqual(
            [row["decision"] for row in report["rows"][:2]], ["manual_review"] * 2
        )
        alias["consent"] = decline["consent"] = "verified"
        _, report, _ = self.run_cli()
        self.assertEqual(
            [row["decision"] for row in report["rows"][:2]],
            [
                "candidate_absorb_cost_and_release",
                "candidate_release_without_charge",
            ],
        )
        alias["delivery"] = "delivered"
        self.relay["rows"].append(
            {
                "provider_request_digest": decline["provider_request_digest"],
                "quota": 0,
                "model": self.plan["rows"][1]["model"],
            }
        )
        _, report, _ = self.run_cli()
        self.assertEqual(
            [row["decision"] for row in report["rows"][:2]], ["manual_review"] * 2
        )

    def test_rounding_requires_consent_delivery_and_a_proven_cost_basis(self):
        case = self.evidence["cases"][2]
        case.update(delivery="delivered", consent="verified", supplier="debit_verified")
        _, report, _ = self.run_cli()
        self.assertEqual(report["rows"][2]["decision"], "candidate_accept_rounding")
        case["consent"] = "not_verified"
        _, report, _ = self.run_cli()
        self.assertEqual(report["rows"][2]["decision"], "manual_review")
        case["consent"] = "verified"
        case["cost"].update(prompt=240, output=0, cached=0, input_rate=1000000)
        _, report, _ = self.run_cli()
        self.assertIn("cost_not_explained_by_rounding", report["rows"][2]["gaps"])
        case["cost"]["cached"] = None
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "invalid_cost_values"))

    def test_evidence_must_bind_to_the_window_and_unique_known_receipts(self):
        self.evidence["cases"].append(self.evidence["cases"][0])
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "unbound_or_duplicate_case"))
        self.evidence["cases"].pop()
        self.evidence["window_digest"] = "0" * 64
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "evidence_scope_mismatch"))
