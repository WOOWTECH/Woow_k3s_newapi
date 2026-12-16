"""Offline validation for the dedicated OpenRouter staging acceptance.

Pass decoded JSON objects. Decode fractional numbers with Decimal to preserve
their wire values. Key and generation validators take the inner data object.
Only transport code can enforce one submission per model and supply an approved
endpoint slug that matches exactly one eligible endpoint.
"""

import re
from decimal import Decimal
from hashlib import sha256
from math import isfinite

__all__ = [
    "PolicyError",
    "audit_generation",
    "audit_reply",
    "build_probe_request",
    "check_key",
    "output_limit",
]

_KEY_NAME = "woow-token-plan-stg-1216"
_LIMIT = Decimal("0.03")
MODELS = (
    "deepseek/deepseek-v4.1-flash",
    "z-ai/glm-5.3-flash",
    "minimax/minimax-m3",
)
_MODELS = frozenset(MODELS)
_OUTPUT_LIMITS = {
    MODELS[0]: 8,
    MODELS[1]: 256,
    MODELS[2]: 256,
}
_CANONICAL = dict(
    zip(
        MODELS,
        (
            "deepseek/deepseek-v4.1-flash-20260910",
            "z-ai/glm-5.3-flash-20260826",
            "minimax/minimax-m3-20260531",
        ),
        strict=True,
    )
)
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*){0,3}")
_MASKED_KEY = re.compile(r"sk-or-v1-[A-Za-z0-9]{3}\.\.\.[A-Za-z0-9]{3,4}")
_ID = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_NUMBER = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")
_TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_read",
    "cache_write",
)
_RECEIPT_FIELDS = {*_TOKEN_FIELDS, "cost", "response_id_sha256"}


class PolicyError(ValueError):
    """A policy violation with a fixed code as its sole argument."""


def _require(condition, code):
    if not condition:
        raise PolicyError(code)


def _object(value, code):
    _require(type(value) is dict, code)
    return value


def _model(model):
    _require(type(model) is str and model in _MODELS, "model")


def output_limit(model) -> int:
    """Return the acceptance limit for one approved model."""
    _model(model)
    return _OUTPUT_LIMITS[model]


def _decimal(value, code):
    if type(value) is int:
        _require(value.bit_length() <= 256, code)
        value = Decimal(value)
    elif type(value) is float:
        _require(isfinite(value), code)
        value = Decimal(str(value))
    elif type(value) is str:
        _require(len(value) <= 128 and _NUMBER.fullmatch(value), code)
        value = Decimal(value)
    _require(type(value) is Decimal and value.is_finite() and value >= 0, code)
    return value


def _cost(value, code):
    cost = _decimal(value, code)
    _require(cost <= _LIMIT and cost.as_tuple().exponent >= -128, code)
    return cost


def _count(value, code, *, minimum=0, maximum=2**31 - 1):
    _require(type(value) is int and minimum <= value <= maximum, code)
    return value


def _hash_id(value, code):
    _require(type(value) is str and _ID.fullmatch(value), code)
    return sha256(value.encode("ascii")).hexdigest()


def check_key(data, *, fresh=True, trusted_binding=False) -> Decimal:
    """Require a dedicated, capped key with positive remaining USD.

    Only use trusted_binding when the caller has independently verified the
    dedicated key. It applies when the API omits the name and supplies a masked
    label. All snapshots require zero reported BYOK usage and positive balance.
    Fresh snapshots also require zero OpenRouter usage and the full remaining limit.
    """
    data = _object(data, "key_shape")
    _require(type(fresh) is bool, "key_fresh")
    _require(type(trusted_binding) is bool, "key_binding")
    _require("error" not in data, "key_shape")
    if "name" in data:
        _require(type(data["name"]) is str and data["name"] == _KEY_NAME, "key_name")
    else:
        _require(trusted_binding, "key_binding")
        label = data.get("label")
        _require(type(label) is str and _MASKED_KEY.fullmatch(label), "key_label")
    _require(
        data.get("is_management_key") is False
        and data.get("is_provisioning_key", False) is False
        and data.get("disabled", False) is False,
        "key_type",
    )
    _require("limit_reset" in data and data["limit_reset"] is None, "key_reset")
    _require(data.get("include_byok_in_limit") is False, "key_byok")
    for field in (
        "byok_usage",
        "byok_usage_daily",
        "byok_usage_weekly",
        "byok_usage_monthly",
    ):
        value = data.get(field) if field == "byok_usage" else data.get(field, 0)
        _require(_decimal(value, "key_byok") == 0, "key_byok")

    limit = _decimal(data.get("limit"), "key_limit")
    remaining = _decimal(data.get("limit_remaining"), "key_remaining")
    usage = _decimal(data.get("usage"), "key_usage")
    _require(0 < limit <= _LIMIT, "key_limit")
    _require(0 < remaining <= limit, "key_remaining")
    _require(usage < limit, "key_usage")
    if fresh:
        _require(usage == 0 and remaining == limit, "key_fresh")
        for field in ("usage_daily", "usage_weekly", "usage_monthly"):
            _require(_decimal(data.get(field, 0), "key_usage") == 0, "key_fresh")
    return remaining


def _wire_price(value):
    _require(type(value) in (Decimal, str), "price_ceiling")
    price = _decimal(value, "price_ceiling")
    number = float(price)
    _require(isfinite(number), "price_ceiling")
    _require(price == 0 or number > 0, "price_ceiling")
    # Send the validated decimal value as a JSON string. The float conversion
    # above is retained only for the existing overflow/underflow rejection.
    return format(price, "f")


def build_probe_request(model, slug, ceiling) -> dict:
    """Build one nonstreaming request with USD-per-million token ceilings."""
    _model(model)
    _require(
        type(slug) is str and len(slug) <= 128 and _SLUG.fullmatch(slug),
        "provider_slug",
    )
    ceiling = _object(ceiling, "price_ceiling")
    _require(ceiling.keys() == {"prompt", "completion"}, "price_ceiling")
    limit = output_limit(model)
    return {
        "model": model,
        "messages": [{"role": "user", "content": "Reply OK."}],
        "max_tokens": limit,
        "stream": False,
        "reasoning": (
            {"enabled": False}
            if model == MODELS[0]
            else {"effort": "low", "exclude": True}
        ),
        "provider": {
            "only": [slug],
            "order": [slug],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "request": _wire_price("0"),
                "prompt": _wire_price(ceiling["prompt"]),
                "completion": _wire_price(ceiling["completion"]),
            },
        },
    }


def _tokens(values, code, *, max_output):
    prompt = _count(values.get("prompt_tokens"), code, minimum=1)
    completion = _count(
        values.get("completion_tokens"), code, minimum=1, maximum=max_output
    )
    total = _count(values.get("total_tokens"), code)
    cache_read = _count(values.get("cache_read"), code, maximum=prompt)
    cache_write = _count(values.get("cache_write"), code, maximum=prompt)
    _require(total == prompt + completion and cache_read + cache_write <= prompt, code)
    return dict(
        zip(_TOKEN_FIELDS, (prompt, completion, total, cache_read, cache_write))
    )


def audit_reply(model, raw) -> dict:
    """Allowlist the two cache counters, token totals, USD cost and ID digest."""
    _model(model)
    limit = output_limit(model)
    raw = _object(raw, "reply_shape")
    _require("error" not in raw and raw.get("model") == model, "reply_model")
    digest = _hash_id(raw.get("id"), "reply_id")
    choices = raw.get("choices")
    _require(type(choices) is list and len(choices) == 1, "reply_choices")
    choice = _object(choices[0], "reply_choices")
    _require(
        "error" not in choice and choice.get("finish_reason") == "stop", "reply_finish"
    )
    message = _object(choice.get("message"), "reply_message")
    content = message.get("content")
    _require(
        message.get("role") == "assistant"
        and type(content) is str
        and content.strip()
        and not message.get("tool_calls")
        and not message.get("function_call")
        and not message.get("refusal"),
        "reply_message",
    )

    usage = _object(raw.get("usage"), "reply_usage")
    _require(usage.get("is_byok", False) is False, "reply_byok")
    metadata = raw.get("openrouter_metadata")
    if metadata is not None:
        metadata = _object(metadata, "reply_metadata")
        _require(metadata.get("is_byok", False) is False, "reply_byok")
    cache = _object(usage.get("prompt_tokens_details"), "reply_cache")
    receipt = _tokens(
        {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "cache_read": cache.get("cached_tokens"),
            "cache_write": cache.get("cache_write_tokens"),
        },
        "reply_usage",
        max_output=limit,
    )
    completion_details = usage.get("completion_tokens_details")
    if completion_details is not None:
        details = _object(completion_details, "reply_usage")
        _count(
            details.get("reasoning_tokens", 0),
            "reply_usage",
            maximum=receipt["completion_tokens"],
        )
    cost = _cost(usage.get("cost"), "reply_cost")
    return {
        **receipt,
        "cost": format(cost, "f") if cost else "0",
        "response_id_sha256": digest,
    }


def audit_generation(model, raw_generation_data, receipt) -> bool:
    """Require a matching completed, non-BYOK generation or raise PolicyError.

    OpenRouter's finish_reason drives acceptance. The provider's native reason
    is advisory. The nullable native_tokens_cached field confirms cache reads.
    """
    _model(model)
    limit = output_limit(model)
    receipt = _object(receipt, "receipt_shape")
    _require(receipt.keys() == _RECEIPT_FIELDS, "receipt_shape")
    _tokens(receipt, "receipt_usage", max_output=limit)
    digest = receipt["response_id_sha256"]
    _require(type(digest) is str and _DIGEST.fullmatch(digest), "receipt_id")
    _require(type(receipt["cost"]) is str, "receipt_cost")
    cost = _cost(receipt["cost"], "receipt_cost")

    data = _object(raw_generation_data, "generation_shape")
    _require("error" not in data, "generation_model")
    reported_model = data.get("model")
    canonical_model = reported_model == _CANONICAL[model]
    _require(reported_model == model or canonical_model, "generation_model")
    _require(_hash_id(data.get("id"), "generation_id") == digest, "generation_id")
    _require(
        data.get("finish_reason") == "stop"
        and data.get("cancelled") is False
        and data.get("streamed", False) is False,
        "generation_finish",
    )
    _require(data.get("is_byok") is False, "generation_byok")
    attempts = data.get("provider_responses")
    if canonical_model or attempts is not None:
        _require(type(attempts) is list and len(attempts) == 1, "generation_attempts")
        attempt = _object(attempts[0], "generation_attempts")
        _require(
            type(attempt.get("status")) is int
            and attempt["status"] == 200
            and attempt.get("is_byok") is False
            and isinstance(attempt.get("endpoint_id"), str)
            and bool(attempt["endpoint_id"])
            and attempt.get("routed_service_tier") in (None, "default")
            and attempt.get("model_permaslug") == _CANONICAL[model]
            and attempt.get("provider_name") == data.get("provider_name")
            and not attempt.get("error"),
            "generation_attempts",
        )

    normalized_prompt = _count(data.get("tokens_prompt"), "generation_usage", minimum=1)
    normalized_output = _count(
        data.get("tokens_completion"),
        "generation_usage",
        minimum=1,
        maximum=limit,
    )
    prompt = _count(
        data.get("native_tokens_prompt", normalized_prompt),
        "generation_usage",
        minimum=1,
    )
    completion = _count(
        data.get("native_tokens_completion", normalized_output),
        "generation_usage",
        minimum=1,
        maximum=limit,
    )
    _require(
        prompt == receipt["prompt_tokens"]
        and completion == receipt["completion_tokens"],
        "generation_usage",
    )
    _require("native_tokens_cached" in data, "generation_cache")
    cached = data["native_tokens_cached"]
    if cached is not None or receipt["cache_read"]:
        _require(
            _count(cached, "generation_cache") == receipt["cache_read"],
            "generation_cache",
        )
    _require(
        _cost(data.get("total_cost"), "generation_cost") == cost, "generation_cost"
    )
    return True
