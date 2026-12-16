"""Bounded staging-only acceptance. No command-line key, free-form prompt or automatic retry."""

import base64
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from decimal import Decimal as D
from pathlib import Path
from typing import NamedTuple

from token_plan_policy import (
    _CANONICAL,
    _ID,
    _KEY_NAME,
    MODELS,
    PolicyError,
    audit_generation,
    audit_reply,
    build_probe_request,
    check_key,
    output_limit,
)
from token_plan_transport import OpenRouter, Refused


class EndpointPin(NamedTuple):
    slug: str
    provider: str
    prompt: str
    completion: str
    cache: str


PINS = {
    MODELS[0]: EndpointPin("wafer/us", "Wafer", "0.05", "0.48", "0.018"),
    MODELS[1]: EndpointPin("z-ai/fp8", "Z.AI", "0.15", "0.50", "0.03"),
    MODELS[2]: EndpointPin("minimax", "Minimax", "0.30", "1.20", "0.06"),
}
NAMESPACE = "paas-stg-system"
NAME = _KEY_NAME
STATE = Path.home() / ".woow-token-plan-staging-1216"
_GET_BACKOFF = (1, 2, 4)
POLICY_VERSION = "strict-chat-v2"


def require(ok, code):
    if not ok:
        raise PolicyError(code)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def price(row, field):
    v = D(str(row.get(field, "0")))
    require(v.is_finite() and v >= 0 and v <= 1, "invalid_price")
    return v * 1_000_000


def endpoint(model, entry):
    slug, provider, inp, out, cache = PINS[model]
    matches = [
        r
        for r in entry["endpoints"]
        if r["tag"] == slug or r["tag"].startswith(slug + "/")
    ]
    require(len(matches) == 1, "ambiguous_endpoint")
    row = matches[0]
    require(
        row["tag"] == slug
        and row["provider_name"] == provider
        and row["model_id"] == model,
        "route_changed",
    )
    require(
        type(row["status"]) is int
        and row["status"] == 0
        and row.get("service_tier") is None,
        "endpoint_down",
    )
    require(
        row["context_length"] >= 65536
        and row["max_completion_tokens"] >= 4096
        and (row.get("max_prompt_tokens") is None or row["max_prompt_tokens"] >= 65528),
        "endpoint_limits",
    )
    require(
        {"max_tokens", "reasoning"} <= set(row["supported_parameters"]),
        "endpoint_unsupported",
    )
    prices = row["pricing"]
    require(
        set(prices)
        <= {
            "prompt",
            "completion",
            "input_cache_read",
            "input_cache_write",
            "discount",
            "request",
            "internal_reasoning",
            "image",
            "web_search",
            "audio",
        },
        "unpriced_metric",
    )
    require(
        all(
            price(prices, k) == 0
            for k in set(prices) - {"prompt", "completion", "input_cache_read"}
        ),
        "extra_price",
    )
    require(
        tuple(price(prices, k) for k in ("prompt", "completion", "input_cache_read"))
        == tuple(map(D, (inp, out, cache))),
        "price_changed",
    )
    admitted = build_probe_request(model, slug, {"prompt": inp, "completion": out})
    return admitted


def store_exclusive(folder, name, record):
    path = folder / name
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise PolicyError("attempt_already_exists") from None
    with os.fdopen(fd, "w") as fp:
        json.dump(record, fp, sort_keys=True)
        fp.flush()
        os.fsync(fp.fileno())
    parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def validate_text_reply(model, raw, receipt):
    # Only nonbillable provider metadata may be omitted from the gateway's public representation.
    require(
        raw.get("provider") == PINS[model].provider
        and raw.get("object") == "chat.completion",
        "provider_mismatch",
    )
    require(
        raw.get("service_tier") in (None, "default") and not receipt["cache_write"],
        "extra_cost",
    )
    usage = raw["usage"]
    fields = {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "prompt_tokens_details",
        "completion_tokens_details",
        "cost",
        "is_byok",
        "cost_details",
        "server_tool_use",
    }
    require(not set(usage) - fields, "unknown_cost_field")
    for field, allowed in [
        ("prompt_tokens_details", {"cached_tokens", "cache_write_tokens"}),
        ("completion_tokens_details", {"reasoning_tokens"}),
        ("server_tool_use", set()),
    ]:
        values = usage.get(field, {})
        require(
            isinstance(values, dict)
            and all(
                type(v) is int and v == 0 for k, v in values.items() if k not in allowed
            ),
            "extra_units",
        )
    choice = raw["choices"][0]
    require(
        type(choice.get("index")) is int
        and choice["index"] == 0
        and choice.get("logprobs") is None,
        "choice_mismatch",
    )
    msg = choice["message"]
    require(
        not any(
            msg.get(k)
            for k in (
                "images",
                "audio",
                "annotations",
                "tool_calls",
                "refusal",
                "function_call",
            )
        ),
        "unsupported_message",
    )
    require(type(raw.get("created")) is int and raw["created"] > 0, "created")
    require(
        usage.get("completion_tokens_details", {}).get("reasoning_tokens", 0)
        < receipt["completion_tokens"],
        "hidden_only",
    )


def key_status(client, fresh):
    data = client.key_info()
    remaining = check_key(
        data, fresh=fresh, trusted_binding=client.matches_key_label(data.get("label"))
    )
    used = D(str(data["usage"]))
    limit = D(str(data["limit"]))
    require(limit == D("0.03"), "key_usage_drift")
    exact = limit - used
    require(
        remaining == exact
        or (
            abs(remaining - exact) <= D("1e-17")
            and float(remaining) == 0.03 - float(used)
        ),
        "key_usage_drift",
    )
    return used, remaining


def wait_generation(client, raw_id, clock):
    clock(3)
    for delay in (*_GET_BACKOFF, None):
        try:
            return client.generation(raw_id)
        except Refused as error:
            if error.args != ("http_status",) or error.status != 404 or delay is None:
                raise
        clock(delay)


def wait_charge(client, before, remaining, cost, clock, *, evidence=None):
    for delay in (*_GET_BACKOFF, None):
        after, left = key_status(client, False)
        if evidence is not None:
            evidence.update(
                delta_usd=format(after - before, "f"),
                balance_matches=after == before + cost,
            )
        if after == before + cost:
            return after
        require(
            (after, left) == (before, remaining) and delay is not None,
            "unreconciled_cost",
        )
        clock(delay)


def answer_class(text):
    """Only the exact fixed response can pass. Never persist the actual text."""
    if text == "OK":
        return "exact"
    if text.strip() == "OK":
        return "whitespace"
    if text.strip().upper() == "OK":
        return "case"
    if re.fullmatch(r"(?i)ok[.。!！]", text.strip()):
        return "punctuation"
    return "other"


def generation_check(model, receipt, generation):
    # Retain only predicates. No raw data, provider request IDs or error messages.
    ref = generation.get("id")
    name = generation.get("model")
    attempts = generation.get("provider_responses")
    return {
        "attempt_count": len(attempts) if type(attempts) is list else None,
        "stopped": generation.get("finish_reason") == "stop",
        "not_cancelled": generation.get("cancelled") is False,
        "no_byok": generation.get("is_byok") is False,
        "id_matches": type(ref) is str
        and bool(_ID.fullmatch(ref))
        and hashlib.sha256(ref.encode("ascii")).hexdigest()
        == receipt["response_id_sha256"],
        "model_match": "exact"
        if name == model
        else ("canonical" if name == _CANONICAL[model] else "other"),
        "provider_matches": generation.get("provider_name") == PINS[model].provider,
        "streamed": generation.get("streamed")
        if type(generation.get("streamed")) is bool
        else None,
        "normalized_equals_chat": all(
            generation.get(f"tokens_{side}") == receipt[f"{side}_tokens"]
            for side in ("prompt", "completion")
        ),
        "native_equals_chat": all(
            generation.get(f"native_tokens_{side}") == receipt[f"{side}_tokens"]
            for side in ("prompt", "completion")
        ),
        "cache_equals_chat": generation.get("native_tokens_cached")
        == receipt["cache_read"],
        "amount_matches": generation.get("total_cost") == D(receipt["cost"]),
    }


def cluster_claim(index, identity):
    """Create only. A conflict or uncertain result must stop before any paid POST."""
    marker = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "immutable": True,
        "metadata": {
            "namespace": NAMESPACE,
            "name": f"{NAME}-attempt-{index}",
            "labels": {"woowtech.io/purpose": "token-plan-stg"},
            "annotations": {"woowtech.io/binding-sha256": identity},
        },
    }
    result = subprocess.run(
        [
            "kubectl",
            "--context",
            "woow-k3s",
            "-n",
            NAMESPACE,
            "create",
            "-f",
            "-",
            "-o",
            "name",
        ],
        input=json.dumps(marker).encode(),
        capture_output=True,
        timeout=25,
        check=False,
    )
    require(result.returncode == 0, "cluster_attempt_not_acquired")


def evidence_hash(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def failure_code(error):
    # An exception message can contain private response data. Only keep known codes.
    codes = {
        "generation_shape",
        "generation_model",
        "generation_id",
        "generation_finish",
        "generation_byok",
        "generation_attempts",
        "generation_usage",
        "generation_cache",
        "generation_cost",
        "generation_provider",
        "native_usage_review",
        "unexpected_answer",
        "unreconciled_cost",
        "key_usage_drift",
        "http_status",
        "transport",
        "response_json",
        "response_shape",
        "response_size",
        "response_media",
    }
    if isinstance(error, (PolicyError, Refused)) and str(error) in codes:
        return str(error)
    return "unconfirmed"


def previous_chain(folder, index, identity):
    expected = D(0)
    seen = set()
    for n in range(index):
        reserve = json.loads((folder / f"attempt-{n}.json").read_text())
        event = json.loads((folder / f"receipt-{n}.json").read_text())
        require(event.get("policy_version") == POLICY_VERSION, "previous_receipt")
        check = json.loads((folder / f"check-{n}.json").read_text())
        balance = json.loads((folder / f"balance-{n}.json").read_text())
        reference = json.loads((folder / f"response-{n}.json").read_text())
        receipt = event["receipt"]
        cost = D(receipt["cost"])
        digest = receipt["response_id_sha256"]
        require(
            all(
                r["binding"] == identity and r["index"] == n
                for r in (reserve, event, reference)
            )
            and event["ok"] is True
            and event.get("check_sha256") == evidence_hash(check)
            and event.get("balance_sha256") == evidence_hash(balance)
            and check.get("streamed") is False
            and check.get("answer") == "exact"
            and check.get("audit_failure") is None
            and balance.get("balance_matches") is True
            and balance.get("balance_failure") is None
            and D(balance["delta_usd"]) == cost
            and check.get("response_id_sha256")
            == balance.get("response_id_sha256")
            == digest
            and reserve["status"] == "reserved_no_retry"
            and event["model"] == reserve["model"] == MODELS[n]
            and D(reserve["before_usd"]) == expected
            and event["provider"] == PINS[MODELS[n]].provider
            and event["client_posts"] == 1
            and event["customer_charge"] is False
            and reference["response_id_sha256"] == digest
            and re.fullmatch("[a-f0-9]{64}", digest)
            and digest not in seen
            and D(0) < cost <= D("0.001")
            and expected + cost == D(event["cumulative_usd"]),
            "previous_receipt",
        )
        expected += cost
        seen.add(digest)
    return expected, seen


def stage(client, index, folder, identity, *, clock=time.sleep, claim=cluster_claim):
    require(
        type(index) is int
        and 0 <= index < 3
        and re.fullmatch("[a-f0-9]{64}", identity),
        "binding",
    )
    model = MODELS[index]
    require(not (folder / f"attempt-{index}.json").exists(), "attempt_already_exists")
    before_expected, seen = previous_chain(folder, index, identity)
    if index == 0:
        for later in MODELS[1:]:
            endpoint(later, client.endpoint_data(later))
    admitted = endpoint(model, client.endpoint_data(model))
    before, remaining = key_status(client, index == 0)
    require(before == before_expected and remaining >= D("0.001"), "uncertain_balance")
    request_hash = hashlib.sha256(
        json.dumps(admitted, sort_keys=True).encode()
    ).hexdigest()
    store_exclusive(
        folder,
        f"attempt-{index}.json",
        {
            "utc": now(),
            "index": index,
            "model": model,
            "binding": identity,
            "body_sha256": request_hash,
            "before_usd": str(before),
            "status": "reserved_no_retry",
        },
    )
    claim(index, identity)
    raw = client.chat(admitted)
    # Persist a compact diagnostic reference even when the provider returned a wrong model.
    if type(raw) is dict and type(raw.get("id")) is str and _ID.fullmatch(raw["id"]):
        store_exclusive(
            folder,
            f"response-{index}.json",
            {
                "index": index,
                "binding": identity,
                "response_id_sha256": hashlib.sha256(
                    raw["id"].encode("ascii")
                ).hexdigest(),
                "utc": now(),
            },
        )
    receipt = audit_reply(model, raw)
    validate_text_reply(model, raw, receipt)
    require(
        receipt["prompt_tokens"] <= (256 if model == MODELS[2] else 128)
        and receipt["completion_tokens"] <= output_limit(model)
        and D(0) < D(receipt["cost"]) <= D("0.001"),
        "amount_review",
    )
    inp, out, cache = map(D, PINS[model][2:])
    expected = (
        (receipt["prompt_tokens"] - receipt["cache_read"]) * inp
        + receipt["cache_read"] * cache
        + receipt["completion_tokens"] * out
    ) / 1_000_000
    require(expected == D(receipt["cost"]), "charge_differs_from_endpoint")
    require(receipt["response_id_sha256"] not in seen, "duplicate_generation")
    # A valid, priced chat may be billed even when delivery cannot be certified.
    # A balance match alone must never create a receipt or unlock a later model.
    check = {
        "stream_requested": admitted["stream"],
        "complete_chat": True,
        "answer": answer_class(raw["choices"][0]["message"]["content"]),
        "response_id_sha256": receipt["response_id_sha256"],
        "audit_failure": None,
    }
    failure = None
    try:
        generation = wait_generation(client, raw["id"], clock)
        check.update(generation_check(model, receipt, generation))
        require(check["provider_matches"], "generation_provider")
        require(check["native_equals_chat"], "native_usage_review")
        audit_generation(model, generation, receipt)
        require(check["answer"] == "exact", "unexpected_answer")
    except (PolicyError, Refused, OSError) as error:
        failure = error
        check["audit_failure"] = failure_code(error)
    store_exclusive(folder, f"check-{index}.json", check)
    balance = {
        "response_id_sha256": receipt["response_id_sha256"],
        "balance_matches": None,
        "balance_failure": None,
    }
    try:
        after = wait_charge(
            client, before, remaining, D(receipt["cost"]), clock, evidence=balance
        )
    except (PolicyError, Refused, OSError) as error:
        balance["balance_failure"] = failure_code(error)
        if failure is None:
            raise
    finally:
        store_exclusive(folder, f"balance-{index}.json", balance)
    if failure is not None:
        raise failure
    event = {
        "policy_version": POLICY_VERSION,
        "check_sha256": evidence_hash(check),
        "balance_sha256": evidence_hash(balance),
        "index": index,
        "utc": now(),
        "binding": identity,
        "model": model,
        "ok": True,
        "receipt": receipt,
        "vendor_attempt_detail": bool(generation.get("provider_responses")),
        "client_posts": 1,
        "vendor_retry_independently_verified": False,
        "provider": PINS[model].provider,
        "cumulative_usd": str(after),
        "customer_charge": False,
    }
    store_exclusive(folder, f"receipt-{index}.json", event)
    return event


def binding():
    # Only this purpose-created immutable Secret. Values stay in the process and TLS transport.
    fmt = '{.metadata.uid}{"\\n"}{.metadata.labels.woowtech\\.io/purpose}{"\\n"}{.immutable}{"\\n"}{.data.operator-confirmed}{"\\n"}{.data.api-key}'
    proc = subprocess.run(
        [
            "kubectl",
            "--context",
            "woow-k3s",
            "-n",
            NAMESPACE,
            "get",
            "secret",
            NAME,
            "-o",
            "jsonpath=" + fmt,
        ],
        capture_output=True,
        timeout=25,
        check=False,
    )
    require(proc.returncode == 0, "dedicated_secret_unavailable")
    fields = proc.stdout.decode("ascii").splitlines()
    require(len(fields) == 5, "incomplete_binding")
    uid, purpose, immutable, confirmation, encoded = fields
    require(
        base64.b64decode(confirmation, validate=True) == b"fresh-capped-no-byok-v1",
        "operator_confirmation",
    )
    require(
        purpose == "token-plan-stg"
        and immutable == "true"
        and re.fullmatch("[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", uid),
        "wrong_secret",
    )
    token = base64.b64decode(encoded, validate=True).decode("ascii")
    require(re.fullmatch(r"sk-or-v1-[A-Za-z0-9_-]{40,160}", token), "invalid_key_type")
    return token, hashlib.sha256(
        (NAMESPACE + "/" + NAME + "/" + uid).encode()
    ).hexdigest()


def route_digest():
    requests = [
        build_probe_request(
            model, pin.slug, {"prompt": pin.prompt, "completion": pin.completion}
        )
        for model, pin in PINS.items()
    ]
    return hashlib.sha256(
        json.dumps([PINS, requests], sort_keys=True).encode()
    ).hexdigest()


def main():
    if not sys.argv[1:]:
        print("Preview only. No credentials read. No network calls.")
        for model in MODELS:
            print(model, PINS[model][0], f"max_tokens={output_limit(model)}")
        return
    (action,) = sys.argv[1:]
    require(action in ["--preflight", "--paid-pair", "--paid-minimax"], "unknown_mode")
    key, identity = binding()
    client = OpenRouter(key)
    STATE.mkdir(mode=0o700, exist_ok=True)
    require(
        not STATE.is_symlink()
        and STATE.stat().st_uid == os.geteuid()
        and not STATE.stat().st_mode & 0o077,
        "private_directory",
    )
    if action == "--preflight":
        for m in MODELS:
            endpoint(m, client.endpoint_data(m))
        key_status(client, True)
        if not (STATE / "preflight.json").exists():
            store_exclusive(
                STATE,
                "preflight.json",
                {"binding": identity, "utc": now(), "routes": route_digest()},
            )
    proof = json.loads((STATE / "preflight.json").read_text())
    require(
        proof["binding"] == identity
        and proof.get("routes") == route_digest()
        and datetime.datetime.fromisoformat(proof["utc"])
        <= datetime.datetime.now(datetime.timezone.utc),
        "preflight_mismatch",
    )
    if action == "--preflight":
        print("Dedicated key and routes verified, inference requests 0")
        return
    for i in [0, 1] if action == "--paid-pair" else [2]:
        result = stage(client, i, STATE, identity)
        print(
            "Receipt verified",
            result["model"],
            result["receipt"]["cost"],
            "USD",
            flush=True,
        )


if __name__ == "__main__":
    try:
        main()
    except (
        ArithmeticError,
        KeyError,
        OSError,
        RecursionError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as e:
        print(
            "Acceptance blocked",
            str(e)
            if isinstance(e, (PolicyError, Refused)) and re.fullmatch("[a-z_]+", str(e))
            else type(e).__name__,
            "Do not retry a reserved request.",
        )
        sys.exit(2)
