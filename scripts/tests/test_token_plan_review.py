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
        self.settled_row = self.plan["rows"][2]
        receipt = self.settled_row["provider_request_digest"]
        self.settled_debit = next(
            row
            for row in self.relay["rows"]
            if row["provider_request_digest"] == receipt
        )
        self.settled_evidence = self.evidence["cases"][2]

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
        for row in report["rows"][2:4]:
            self.assertIsNone(row["rounding"])
            self.assertEqual(row["decision"], "manual_review")
            self.assertIn("supplier_evidence_missing", row["gaps"])
            self.assertIn("relay_billing_basis_unverified", row["gaps"])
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

    def settled_case(self, plan_quota, relay_quota, **cost_overrides):
        row = dict(self.settled_row, actual_quota=plan_quota)
        case = self.settled_evidence
        cost = dict(
            case["cost"],
            relay_version="v1.0.0-rc.44",
            relay_billing_mode="text_ratio",
        )
        cost.update(cost_overrides)
        self.plan["rows"] = [row]
        self.relay["rows"] = [dict(self.settled_debit, quota=relay_quota)]
        self.evidence["cases"] = [
            dict(
                case,
                cost=cost,
                delivery="delivered",
                consent="verified",
                supplier="debit_verified",
            )
        ]

    def test_rc44_matches_isolated_usage_and_older_minimax_rows(self):
        for prompt, output, cached, rates, plan, relay, remainder, decision in (
            (
                21,
                2,
                0,
                (38750, 372000, 13950),
                2,
                2,
                557750,
                "recorded_settlement_consistent",
            ),
            (
                21,
                2,
                0,
                (116250, 387500, 23250),
                4,
                3,
                216250,
                "candidate_accept_rounding",
            ),
            (
                21,
                2,
                0,
                (232500, 930000, 46500),
                7,
                7,
                742500,
                "recorded_settlement_consistent",
            ),
            (
                2000,
                8,
                1000,
                (195000, 780000, 39000),
                241,
                240,
                240000,
                "candidate_accept_rounding",
            ),
            (
                2000,
                8,
                0,
                (195000, 780000, 39000),
                397,
                396,
                240000,
                "candidate_accept_rounding",
            ),
        ):
            with self.subTest(prompt=prompt, cached=cached, rates=rates):
                input_rate, output_rate, cache_rate = rates
                self.settled_case(
                    plan,
                    relay,
                    prompt=prompt,
                    output=output,
                    cached=cached,
                    input_rate=input_rate,
                    output_rate=output_rate,
                    cache_rate=cache_rate,
                )
                code, report, _ = self.run_cli()
                row = report["rows"][0]
                self.assertEqual(row["decision"], decision)
                self.assertEqual(code, int(plan != relay))
                self.assertEqual(
                    row["rounding"],
                    {
                        "plan_ceiling_quota": plan,
                        "relay_expected_quota": relay,
                        "remainder_millionths": remainder,
                    },
                )
                self.assertTrue(report["advisory_only"])
                self.assertFalse(report["changes_made"])

    def test_rc44_half_unit_and_minimum_boundaries(self):
        for rate, plan, relay, decision in (
            (1499999, 2, 1, "candidate_accept_rounding"),
            (1500000, 2, 2, "recorded_settlement_consistent"),
            (1500001, 2, 2, "recorded_settlement_consistent"),
            (2000000, 2, 2, "recorded_settlement_consistent"),
            (1, 1, 1, "recorded_settlement_consistent"),
        ):
            with self.subTest(rate=rate):
                self.settled_case(
                    plan, relay, prompt=1, output=0, cached=0, input_rate=rate
                )
                _, report, _ = self.run_cli()
                self.assertEqual(report["rows"][0]["decision"], decision)
        self.settled_case(0, 1, prompt=1, output=0, cached=1, cache_rate=0)
        _, report, _ = self.run_cli()
        self.assertEqual(report["rows"][0]["decision"], "candidate_accept_rounding")
        self.evidence["cases"][0]["cost"].update(prompt=0, cached=0)
        code, report, _ = self.run_cli()
        self.assertEqual((code, report["reason"]), (2, "invalid_cost_values"))

    def test_rc44_requires_verified_version_mode_and_matching_amounts(self):
        self.settled_case(
            2, 1, prompt=21, output=2, cached=0, input_rate=38750, output_rate=372000
        )
        _, report, _ = self.run_cli()
        self.assertEqual(report["rows"][0]["decision"], "manual_review")
        self.assertIn("cost_not_explained_by_rounding", report["rows"][0]["gaps"])
        self.relay["rows"][0]["quota"] = 2
        case = self.evidence["cases"][0]
        for key, value in (
            ("relay_version", "v1.0.0-rc.45"),
            ("relay_billing_mode", "tiered"),
            ("relay_billing_mode", None),
            ("basis_verified", False),
        ):
            with self.subTest(key=key, value=value):
                original = case["cost"][key]
                case["cost"][key] = value
                code, report, stdout = self.run_cli()
                self.assertEqual(code, 1)
                self.assertEqual(report["rows"][0]["decision"], "manual_review")
                self.assertIsNone(report["rows"][0]["rounding"])
                self.assertNotIn("v1.0.0-rc.45", stdout)
                case["cost"][key] = original

    def test_rc44_saturation_requires_manual_review(self):
        self.settled_case(
            2**31,
            2**31 - 1,
            prompt=1,
            output=0,
            cached=0,
            input_rate=2**31 * 1000000,
        )
        self.plan["rows"][0]["max_quota"] = 2**31
        code, report, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(report["rows"][0]["decision"], "manual_review")
        self.assertIn("relay_quota_out_of_range", report["rows"][0]["gaps"])

    def test_rc53_shares_the_rc44_text_ratio_basis_and_others_stay_unverified(self):
        # PROD-ALIGN A2 (2026-12-26): the production relay moves to rc.53.
        for version, decision in (
            ("v1.0.0-rc.53", "candidate_accept_rounding"),
            ("v1.0.0-rc.52", "manual_review"),
            ("v1.0.0-rc.54", "manual_review"),
            ("v1.0.0-rc.53 ", "manual_review"),
        ):
            with self.subTest(version=version):
                self.settled_case(
                    4, 3, prompt=21, output=2, cached=0,
                    input_rate=116250, output_rate=387500, cache_rate=23250,
                    relay_version=version,
                )
                code, report, stdout = self.run_cli()
                row = report["rows"][0]
                self.assertEqual((code, row["decision"]), (1, decision))
                self.assertNotIn(version.strip(), stdout)
                if decision == "manual_review":
                    self.assertIn("relay_billing_basis_unverified", row["gaps"])
                    self.assertIsNone(row["rounding"])
                else:
                    self.assertEqual(row["rounding"]["relay_expected_quota"], 3)

    def test_rounding_requires_consent_delivery_and_a_proven_cost_basis(self):
        case = self.evidence["cases"][2]
        case.update(delivery="delivered", consent="verified", supplier="debit_verified")
        case["cost"].update(
            relay_version="v1.0.0-rc.44", relay_billing_mode="text_ratio"
        )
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
