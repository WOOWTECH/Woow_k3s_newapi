"""Build a LiteLLM HTTP request body and validate its decoded OpenRouter reply.

The caller owns transport and must preserve the upstream provider field.
The returned usage and ID digest are response evidence only. This module
does not contact a provider or establish what was billed.
"""

import re
from hashlib import sha256

from token_plan_adapter import (
    _PINS,
    MAX_CONTEXT,
    MAX_OUTPUT,
    MAX_RESPONSE_BYTES,
    AdapterError,
    _payload,
    prepare_request,
)

_ID = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_MEDIA_COUNTERS = {"audio_tokens", "image_tokens", "video_tokens"}
_CACHE_WRITE_COUNTERS = {"cache_creation_tokens", "cache_write_tokens"}
_PREDICTION_COUNTERS = {"accepted_prediction_tokens", "rejected_prediction_tokens"}
_ZERO_USAGE_COUNTERS = _MEDIA_COUNTERS | _CACHE_WRITE_COUNTERS | _PREDICTION_COUNTERS
_USAGE_FIELDS = {
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "prompt_tokens_details",
    "completion_tokens_details",
    "cost",
    "cost_details",
    "is_byok",
    "server_tool_use",
    "server_tool_use_details",
} | _ZERO_USAGE_COUNTERS


def _require(condition, code):
    if not condition:
        raise AdapterError(code)


def _pin(model):
    _require(type(model) is str and model in _PINS, "model")
    return _PINS[model]


def build_request(model: str, messages: list, max_tokens: int) -> dict:
    """Return a nonstreaming JSON body for POST /v1/chat/completions."""
    pin = _pin(model)
    prepared = prepare_request(
        {"model": model, "messages": messages, "max_tokens": max_tokens}
    )
    request = _payload(prepared, pin)
    request.update(num_retries=0, disable_fallbacks=True)
    return request


def _check_identity(expected_model, response, pin):
    _require(
        type(response) is dict
        and "error" not in response
        and response.get("object") == "chat.completion"
        and response.get("model") == expected_model
        and response.get("provider") == pin.provider,
        "reply_route",
    )
    for details in (
        response,
        response.get("openrouter_metadata"),
        response.get("_hidden_params"),
    ):
        if details is None:
            continue
        _require(
            type(details) is dict
            and details.get("model", expected_model) == expected_model
            and details.get("provider", pin.provider) == pin.provider
            and details.get("custom_llm_provider", "openrouter") == "openrouter"
            and all(
                details.get(key, pin.slug) == pin.slug
                for key in ("provider_slug", "endpoint_tag", "endpoint_slug")
            )
            and details.get("service_tier") in (None, "default")
            and all(
                details.get(flag, False) is False
                for flag in (
                    "stream",
                    "streamed",
                    "is_byok",
                    "fallback",
                    "used_fallback",
                )
            ),
            "reply_route",
        )
    response_id = response.get("id")
    _require(type(response_id) is str and _ID.fullmatch(response_id), "reply_id")
    return sha256(response_id.encode("ascii")).hexdigest()


def _check_choice(response):
    choices = response.get("choices")
    _require(type(choices) is list and len(choices) == 1, "reply_choices")
    choice = choices[0]
    _require(
        type(choice) is dict
        and "error" not in choice
        and "delta" not in choice
        and type(choice.get("index")) is int
        and choice["index"] == 0
        and choice.get("finish_reason") == "stop"
        and choice.get("logprobs") is None,
        "reply_choice",
    )
    msg = choice.get("message")
    _require(
        type(msg) is dict
        and msg.get("role") == "assistant"
        and all(
            msg.get(field) is None or msg[field] == []
            for field in (
                "tool_calls",
                "function_call",
                "refusal",
                "audio",
                "images",
                "annotations",
            )
        ),
        "reply_message",
    )
    content = msg.get("content")
    _require(
        type(content) is str
        and 0 < len(content) <= MAX_RESPONSE_BYTES
        and content.strip(),
        "reply_message",
    )
    try:
        _require(len(content.encode("utf-8")) <= MAX_RESPONSE_BYTES, "reply_message")
    except UnicodeError:
        raise AdapterError("reply_message") from None


def _count(value, low, high):
    return type(value) is int and low <= value <= high


def _zero_or_null(value):
    return value is None or _count(value, 0, 0)


def _details(value, counters, zero_only):
    _require(
        type(value) is dict
        and value.keys() <= counters | zero_only
        and all(_zero_or_null(value[key]) for key in value.keys() & zero_only),
        "reply_usage",
    )
    return value


def _usage(response, pin):
    usage = response.get("usage")
    _require(
        type(usage) is dict
        and usage.keys() <= _USAGE_FIELDS
        and all(
            _zero_or_null(usage[key]) for key in usage.keys() & _ZERO_USAGE_COUNTERS
        )
        and usage.get("is_byok", False) is False,
        "reply_usage",
    )
    prompt, completion, total = (
        usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    )
    _require(
        _count(prompt, 1, MAX_CONTEXT)
        and _count(completion, 1, MAX_OUTPUT)
        and _count(total, 2, MAX_CONTEXT)
        and total == prompt + completion,
        "reply_usage",
    )
    cache = _details(
        usage.get("prompt_tokens_details"),
        {"cached_tokens", "cache_write_tokens"},
        _MEDIA_COUNTERS | {"cache_creation_tokens"},
    )
    read = cache.get("cached_tokens")
    _require(
        _count(read, 0, prompt) and _zero_or_null(cache.get("cache_write_tokens")),
        "reply_cache",
    )
    completion_details = usage.get("completion_tokens_details")
    if completion_details is not None:
        details = _details(
            completion_details,
            {"reasoning_tokens"},
            _MEDIA_COUNTERS | _PREDICTION_COUNTERS,
        )
        reasoning = details.get("reasoning_tokens")
        _require(
            reasoning is None
            or _count(reasoning, 0, 0 if pin.reasoning_disabled else completion - 1),
            "reply_reasoning",
        )
    for key in ("server_tool_use", "server_tool_use_details"):
        if usage.get(key) is not None:
            _details(usage[key], set(), {"web_search_requests"})
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cache_read": read,
        "cache_write": 0,
    }


def validate_response(expected_model: str, response_dict: dict) -> dict:
    """Return normalized counts and a SHA-256 ID digest, or raise AdapterError."""
    pin = _pin(expected_model)
    digest = _check_identity(expected_model, response_dict, pin)
    _check_choice(response_dict)
    return {**_usage(response_dict, pin), "response_id_sha256": digest}
