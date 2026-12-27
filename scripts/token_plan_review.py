"""Offline advisory review of redacted Token Plan and relay ledgers."""

import json
import re
import sys
from pathlib import Path

MAX_BYTES = 65_536
MAX_QUOTA = 2**63 - 1
MAX_RELAY_QUOTA = 2**31 - 1
ENVIRONMENTS = ("staging", "production")
STATES = ("pending", "unknown", "released", "settled")
EXPORT_FIELDS = {"environment", "window_digest", "dedicated", "complete", "rows"}
RECEIPT_FIELDS = {"model", "provider_request_digest"}
EVENTS = ("unknown", "alias_rejected", "upstream_402", "success")
DELIVERY = ("unknown", "delivered", "not_delivered")
CONSENT = ("unknown", "verified", "not_verified")
SUPPLIER = ("unknown", "debit_verified", "no_execution_no_charge")
CASE_FIELDS = {
    "provider_request_digest",
    "event",
    "delivery",
    "consent",
    "supplier",
    "cost",
}
COST_FIELDS = {
    "prompt",
    "output",
    "cached",
    "input_rate",
    "output_rate",
    "cache_rate",
    "basis_verified",
}
RELAY_BASIS_FIELDS = {"relay_version", "relay_billing_mode"}
# Relay versions whose text_ratio settlement expected_quotas() reproduces.
# v1.0.0-rc.44: the original basis. v1.0.0-rc.53 (production relay upgrade,
# PROD-ALIGN A2, owner decision 2026-12-26): upstream service/text_quota.go
# between 633b4c5 (rc.44) and 0143253 (rc.53) only adds Claude cache-token
# billability and the 12h cache-write ratio; the prompt/cached/output path and
# its half-up rounding are unchanged. Any other version stays unverified.
VERIFIED_RELAY_VERSIONS = ("v1.0.0-rc.44", "v1.0.0-rc.53")
MILLION = 1_000_000


class Rejected(ValueError):
    """A fixed diagnostic code suitable for public CLI output."""


def require(condition, code):
    if not condition:
        raise Rejected(code)


def digest(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_json_key")
    return result


def reject_number(_value):
    raise Rejected("non_integer_number")


def read_json(path):
    with Path(path).open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES, "file_too_large")
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_float=reject_number,
        parse_constant=reject_number,
    )


def integer(value, low=0, high=MAX_QUOTA):
    return type(value) is int and low <= value <= high


def validate_export(export, *, plan):
    require(type(export) is dict and export.keys() == EXPORT_FIELDS, "invalid_export")
    require(export["environment"] in ENVIRONMENTS, "invalid_environment")
    require(
        export["dedicated"] is True and export["complete"] is True,
        "incomplete_or_shared",
    )
    require(digest(export["window_digest"]), "invalid_window")
    rows = export["rows"]
    require(
        type(rows) is list and (1 if plan else 0) <= len(rows) <= 200, "invalid_count"
    )
    fields = RECEIPT_FIELDS | (
        {"state", "actual_quota", "max_quota"} if plan else {"quota"}
    )
    receipts = set()
    for row in rows:
        require(type(row) is dict and row.keys() == fields, "invalid_row")
        model = row["model"]
        require(
            type(model) is str and re.fullmatch(r"model/[0-9a-f]{64}", model),
            "model_not_sanitized",
        )
        if plan:
            require(row["state"] in STATES, "invalid_state")
            require(
                integer(row["max_quota"], 1)
                and integer(row["actual_quota"], 0, row["max_quota"])
                and (row["state"] == "settled" or row["actual_quota"] == 0),
                "invalid_quota",
            )
        else:
            require(integer(row["quota"]), "invalid_quota")
        key = row["provider_request_digest"]
        if key is None and plan:
            continue
        require(digest(key), "invalid_digest")
        require(key not in receipts, "duplicate_digest")
        receipts.add(key)


def evidence_by_digest(evidence, plan):
    require(
        type(evidence) is dict
        and evidence.keys() == {"environment", "window_digest", "cases"},
        "invalid_evidence",
    )
    require(
        evidence["environment"] == plan["environment"]
        and evidence["window_digest"] == plan["window_digest"],
        "evidence_scope_mismatch",
    )
    cases = evidence["cases"]
    require(
        type(cases) is list and len(cases) <= len(plan["rows"]), "invalid_case_count"
    )
    known = {row["provider_request_digest"] for row in plan["rows"]}
    result = {}
    for case in cases:
        require(type(case) is dict and case.keys() == CASE_FIELDS, "invalid_case")
        key = case["provider_request_digest"]
        require(
            digest(key) and key in known and key not in result,
            "unbound_or_duplicate_case",
        )
        require(
            case["event"] in EVENTS
            and case["delivery"] in DELIVERY
            and case["consent"] in CONSENT
            and case["supplier"] in SUPPLIER,
            "invalid_case_status",
        )
        cost = case["cost"]
        if cost is not None:
            require(
                type(cost) is dict
                and COST_FIELDS <= cost.keys() <= COST_FIELDS | RELAY_BASIS_FIELDS
                and all(
                    cost.get(field) is None or type(cost[field]) is str
                    for field in RELAY_BASIS_FIELDS
                ),
                "invalid_cost",
            )
            require(
                type(cost["basis_verified"]) is bool
                and integer(cost["prompt"], 1)
                and integer(cost["output"])
                and cost["prompt"] + cost["output"] <= MAX_QUOTA
                and integer(cost["cached"], 0, cost["prompt"])
                and integer(cost["input_rate"], 1)
                and integer(cost["output_rate"], 1)
                and integer(cost["cache_rate"]),
                "invalid_cost_values",
            )
        result[key] = case
    return result


def expected_quotas(cost):
    uncached = cost["prompt"] - cost["cached"]
    weighted = (
        uncached * cost["input_rate"]
        + cost["cached"] * cost["cache_rate"]
        + cost["output"] * cost["output_rate"]
    )
    floor, remainder = divmod(weighted, MILLION)
    # Verified text-ratio evidence has billable tokens and a nonzero ratio.
    relay_quota = max(1, floor + (remainder >= MILLION // 2))
    return floor + bool(remainder), relay_quota, remainder


def review_row(row, debit, issue, case, incomplete):
    gaps = []
    event = case.get("event", "unknown")
    delivery = case.get("delivery", "unknown")
    consent = case.get("consent", "unknown")
    supplier = case.get("supplier", "unknown")
    cost = case.get("cost")

    if issue == "missing_digest":
        gaps.append("request_digest_missing")
    if event == "unknown":
        gaps.append("outcome_unverified")
    if delivery == "unknown":
        gaps.append("delivery_unverified")
    if consent != "verified":
        gaps.append("consent_unverified")
    if supplier == "unknown":
        gaps.append("supplier_evidence_missing")
    decision = "manual_review"
    rounding = None

    # The exception candidates require positive evidence. Absence from a relay
    # export alone never establishes absence of execution or a supplier charge.
    if event == "alias_rejected":
        if (
            issue != "unresolved_with_debit"
            or debit["quota"] <= 0
            or delivery == "delivered"
        ):
            gaps.append("alias_evidence_conflict")
        elif supplier == "no_execution_no_charge":
            gaps.append("supplier_relay_conflict")
        elif delivery == "not_delivered" and supplier == "debit_verified":
            decision = "candidate_absorb_cost_and_release"
    elif event == "upstream_402":
        if (
            issue != "unresolved_without_debit"
            or delivery == "delivered"
            or supplier == "debit_verified"
        ):
            gaps.append("decline_evidence_conflict")
        elif delivery == "not_delivered" and supplier == "no_execution_no_charge":
            decision = "candidate_release_without_charge"
    elif event == "success":
        if row["state"] != "settled" or issue not in (None, "amount_mismatch"):
            gaps.append("settlement_evidence_conflict")
        if delivery == "not_delivered":
            gaps.append("settled_delivery_conflict")
        if supplier == "no_execution_no_charge":
            gaps.append("supplier_relay_conflict")
        if cost is None or not cost["basis_verified"]:
            gaps.append("cost_basis_unverified")
        elif (
            cost.get("relay_version") not in VERIFIED_RELAY_VERSIONS
            or cost.get("relay_billing_mode") != "text_ratio"
        ):
            gaps.append("relay_billing_basis_unverified")
        elif row["state"] == "settled" and issue in (None, "amount_mismatch"):
            plan_quota, relay_quota, remainder = expected_quotas(cost)
            rounding = {
                "plan_ceiling_quota": plan_quota,
                "relay_expected_quota": relay_quota,
                "remainder_millionths": remainder,
            }
            if relay_quota > MAX_RELAY_QUOTA:
                gaps.append("relay_quota_out_of_range")
            elif not (
                plan_quota == row["actual_quota"] <= row["max_quota"]
                and relay_quota == debit["quota"]
            ):
                gaps.append("cost_not_explained_by_rounding")
            elif not gaps:
                decision = (
                    "candidate_accept_rounding"
                    if plan_quota != relay_quota
                    else "recorded_settlement_consistent"
                )

    if incomplete:
        gaps.append("incomplete_ledger_window")
    return {
        "decision": "manual_review" if gaps else decision,
        "event": event,
        "gaps": gaps,
        "rounding": rounding,
        "ledger_issue": issue,
        "plan_state": row["state"],
        "plan_quota": row["actual_quota"],
        "relay_quota": debit["quota"] if debit is not None else None,
    }


def ledger_issue(row, debit):
    if row["provider_request_digest"] is None:
        return "missing_digest"
    if debit is not None and debit["model"] != row["model"]:
        return "model_mismatch"
    if row["state"] in ("pending", "unknown"):
        return (
            "unresolved_with_debit" if debit is not None else "unresolved_without_debit"
        )
    if row["state"] == "released" and debit is not None:
        return "released_with_debit"
    if row["state"] == "settled":
        if debit is None:
            return "settled_without_debit"
        if row["actual_quota"] != debit["quota"]:
            return "amount_mismatch"
    return None


def review(plan, relay, evidence=None):
    validate_export(plan, plan=True)
    validate_export(relay, plan=False)
    environment = plan["environment"]
    require(relay["environment"] == environment, "environment_mismatch")
    require(plan["window_digest"] == relay["window_digest"], "different_windows")

    cases = {} if evidence is None else evidence_by_digest(evidence, plan)
    keys = {row["provider_request_digest"] for row in plan["rows"]}
    debits = {row["provider_request_digest"]: row for row in relay["rows"]}
    orphans = [
        number
        for number, row in enumerate(relay["rows"], 1)
        if row["provider_request_digest"] not in keys
    ]

    incomplete = bool(orphans) or any(
        ledger_issue(r, debits.get(r["provider_request_digest"]))
        in (
            "missing_digest",
            "model_mismatch",
            "settled_without_debit",
            "released_with_debit",
        )
        for r in plan["rows"]
    )
    rows = []
    for number, row in enumerate(plan["rows"], 1):
        key = row["provider_request_digest"]
        debit = debits.get(key)
        decision = review_row(
            row, debit, ledger_issue(row, debit), cases.get(key, {}), incomplete
        )
        rows.append(dict(decision, row=number))

    needs_review = bool(orphans) or any(
        row["decision"] != "recorded_settlement_consistent" for row in rows
    )
    return {
        "status": "review_required" if needs_review else "no_exception_found",
        "environment": environment,
        "advisory_only": True,
        "changes_made": False,
        "billing_verified": False,
        "matched": len(debits) - len(orphans),
        "unpaired_relay_rows": orphans,
        "rows": rows,
    }


def main(args):
    try:
        require(len(args) in (2, 3), "expected_plan_relay_and_optional_evidence")
        plan, relay = (read_json(path) for path in args[:2])
        if len(args) == 3:
            evidence = read_json(args[2])
            require(type(evidence) is dict, "invalid_evidence")
        else:
            evidence = None
        report = review(plan, relay, evidence)
    except Rejected as exc:
        report = {"status": "blocked", "reason": str(exc), "changes_made": False}
    except (OSError, ValueError, TypeError, RecursionError):
        report = {"status": "blocked", "reason": "invalid_input", "changes_made": False}
    print(json.dumps(report, sort_keys=True, indent=2))
    return {"no_exception_found": 0, "review_required": 1, "blocked": 2}[
        report["status"]
    ]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
