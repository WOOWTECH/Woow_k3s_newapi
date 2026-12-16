"""One-shot OpenRouter adapter for the private New API rc.44 text channel.

Call prepare_request() on the relay body, then durably admit the logical
request and reserve at least prepared.max_cost_usd before execute(). The
caller owns credentials (including disabling account BYOK), atomic budget,
cross-process idempotency, and settlement. Keep holds for unknown_charge and
review_required. A verified cost is per-generation evidence, not a key debit.

The trusted client uses the existing OpenRouter interface: endpoint_data(model),
chat(payload), and generation(id). It must target OpenRouter directly with
verified TLS, bounded I/O, no redirects or paid retries, and return decoded
objects only after complete HTTP 200 application/json responses. Parse numeric
fractions as Decimal and reject duplicate keys. endpoint_data and generation
return the inner data object. A transport can expose an HTTP failure as an
exception with integer .status. Use a transport sized for the rc.44 envelope.
A decoded relay request must already have passed the caller's raw body limit.
The supplier budget bound assumes the audited 65,536-token context and approved
rates. The wire price cap covers prompt, completion, and request fees. Cache
prices are checked at endpoint preflight and reconciled after generation.
"""

import json
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from threading import Lock
from types import MappingProxyType

MAX_OUTPUT = 4096
MAX_CONTEXT = 65_536
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ROLES = frozenset({"system", "developer", "user", "assistant"})
_ID = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_ENDPOINT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,3})?")


@dataclass(frozen=True)
class _Pin:
    slug: str
    provider: str
    canonical: str
    # USD per million tokens, as sent in provider.max_price.
    prompt: str
    completion: str
    cache: str
    # The same prices in integer nanodollars per token.
    nano: tuple[int, int, int]
    reasoning_disabled: bool = False


_PINS = MappingProxyType(
    {
        "deepseek/deepseek-v4.1-flash": _Pin(
            "wafer/us",
            "Wafer",
            "deepseek/deepseek-v4.1-flash-20260910",
            "0.05",
            "0.48",
            "0.018",
            (50, 480, 18),
            True,
        ),
        "z-ai/glm-5.3-flash": _Pin(
            "z-ai/fp8",
            "Z.AI",
            "z-ai/glm-5.3-flash-20260826",
            "0.15",
            "0.50",
            "0.03",
            (150, 500, 30),
        ),
        "minimax/minimax-m3": _Pin(
            "minimax",
            "Minimax",
            "minimax/minimax-m3-20260531",
            "0.30",
            "1.20",
            "0.06",
            (300, 1200, 60),
        ),
    }
)


class AdapterError(ValueError):
    """A fixed request/adapter error code without input details."""


@dataclass(frozen=True, init=False)
class PreparedRequest:
    model: str
    max_output: int
    _messages: tuple[tuple[str, str], ...] = field(repr=False)
    _used: object = field(repr=False, compare=False)

    def __init__(self, body: bytes | dict):
        model, limit, messages = _validate_request(body)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "max_output", limit)
        object.__setattr__(self, "_messages", messages)
        object.__setattr__(self, "_used", Lock())

    @property
    def max_cost_usd(self) -> Decimal:
        """Supplier cost bound under the pinned rates and context policy."""
        prompt, completion, cache = _PINS[self.model].nano
        input_rate = max(prompt, cache)
        return _usd(
            MAX_CONTEXT * input_rate + self.max_output * max(0, completion - input_rate)
        )


@dataclass(frozen=True)
class Result:
    # The reply contains member-visible text. Persist only evidence.
    reply: dict | None = field(repr=False)
    evidence: dict


def _require(ok, code):
    if not ok:
        raise AdapterError(code)


def _count(value, low=0, high=2**31 - 1):
    return type(value) is int and low <= value <= high


def _object(value, code):
    _require(type(value) is dict, code)
    return value


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "request_json")
    return result


def _reject_constant(_):
    raise AdapterError("request_json")


def _text_size(value, code):
    _require(type(value) is str, code)
    try:
        return len(value.encode("utf-8"))
    except UnicodeError:
        raise AdapterError(code) from None


def prepare_request(body: bytes | dict) -> PreparedRequest:
    """Validate rc.44's nonstreaming text envelope before any transport call."""
    return PreparedRequest(body)


def _validate_request(body):
    if type(body) is bytes:
        _require(len(body) <= MAX_REQUEST_BYTES, "request_size")
        try:
            body = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique,
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError):
            raise AdapterError("request_json") from None
    body = _object(body, "request_shape")
    _require(
        body.keys()
        <= {"model", "messages", "max_tokens", "max_completion_tokens", "stream", "n"},
        "request_fields",
    )
    model = body.get("model")
    _require(type(model) is str and model in _PINS, "model")
    _require(
        body.get("stream", False) is False and _count(body.get("n", 1), 1, 1),
        "request_mode",
    )
    _require(not {"max_tokens", "max_completion_tokens"} <= body.keys(), "output_limit")
    limit = body.get("max_tokens", body.get("max_completion_tokens", 1024))
    _require(_count(limit, 1, MAX_OUTPUT), "output_limit")
    messages = body.get("messages")
    _require(type(messages) is list and 1 <= len(messages) <= 256, "messages")
    remaining = MAX_CONTEXT - limit - 4
    validated = []
    for msg in messages:
        _require(
            type(msg) is dict and msg.keys() == {"role", "content"}, "message_shape"
        )
        role, content = msg["role"], msg["content"]
        _require(type(role) is str and role in _ROLES, "message_role")
        _require(type(content) is str and len(content) <= remaining, "message_text")
        remaining -= 4 + len(role) + _text_size(content, "message_text")
        _require(remaining >= 0, "prompt_budget")
        validated.append((role, content))
    return model, limit, tuple(validated)


def _payload(prepared, pin):
    return {
        "model": prepared.model,
        "messages": [
            {"role": role, "content": text} for role, text in prepared._messages
        ],
        "max_tokens": prepared.max_output,
        "stream": False,
        "reasoning": (
            {"enabled": False}
            if pin.reasoning_disabled
            else {"effort": "low", "exclude": True}
        ),
        "provider": {
            "only": [pin.slug],
            "order": [pin.slug],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": pin.prompt,
                "completion": pin.completion,
                "request": "0",
            },
        },
    }


def _usd(nano):
    return Decimal(f"{nano}e-9")


def _amount(value, code, *, allow_string=False):
    if (type(value) is int and _count(value)) or (
        allow_string
        and type(value) is str
        and len(value) <= 96
        and _NUMBER.fullmatch(value)
    ):
        value = Decimal(value)
    _require(
        type(value) is Decimal
        and value.is_finite()
        and 0 <= value <= 2**31 - 1
        and value.as_tuple().exponent >= -64,
        code,
    )
    return value


def _preflight(data, prepared, pin, endpoint_id):
    rows = _object(data, "endpoint_shape").get("endpoints")
    _require(type(rows) is list, "endpoint_shape")
    matches = []
    for row in rows:
        row = _object(row, "endpoint_shape")
        tag = row.get("tag")
        _require(type(tag) is str, "endpoint_shape")
        if tag == pin.slug or tag.startswith(pin.slug + "/"):
            matches.append(row)
    _require(len(matches) == 1, "endpoint_ambiguous")
    row = matches[0]
    _require(
        row["tag"] == pin.slug
        and row.get("model_id") == prepared.model
        and row.get("provider_name") == pin.provider
        and row.get("service_tier") is None
        and _count(row.get("status"), 0, 0)
        and all(row[key] == endpoint_id for key in ("id", "endpoint_id") if key in row),
        "endpoint_identity",
    )
    prompt_cap = row.get("max_prompt_tokens")
    _require(
        _count(row.get("context_length"), MAX_CONTEXT)
        and _count(row.get("max_completion_tokens"), MAX_OUTPUT)
        and (
            prompt_cap is None or _count(prompt_cap, MAX_CONTEXT - prepared.max_output)
        ),
        "endpoint_limits",
    )
    parameters = row.get("supported_parameters")
    _require(
        type(parameters) is list
        and "max_tokens" in parameters
        and "reasoning" in parameters,
        "endpoint_parameters",
    )
    pricing = _object(row.get("pricing"), "endpoint_price")
    priced = dict(zip(("prompt", "completion", "input_cache_read"), pin.nano))
    zero_only = {
        "input_cache_write",
        "discount",
        "request",
        "internal_reasoning",
        "image",
        "web_search",
        "audio",
    }
    _require(
        priced.keys() <= pricing.keys() <= (priced.keys() | zero_only), "endpoint_price"
    )
    _require(
        all(
            _amount(value, "endpoint_price", allow_string=True)
            == _usd(priced.get(key, 0))
            for key, value in pricing.items()
        ),
        "endpoint_price",
    )


def _zero_counts(values, known):
    _require(
        values.keys() <= known
        and all(v is None or _count(v, 0, 0) for v in values.values()),
        "unknown_charge_fields",
    )


def _check_usage(prepared, usage, evidence):
    usage = _object(usage, "reply_usage")
    _require(usage.get("is_byok") is False, "reply_byok")
    _require(
        usage.keys()
        <= {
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
        },
        "unknown_charge_fields",
    )
    prompt, output, total = (
        usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    )
    _require(
        _count(prompt, 1, MAX_CONTEXT)
        and _count(output, 1, prepared.max_output)
        and _count(total, 2, MAX_CONTEXT)
        and total == prompt + output,
        "reply_usage",
    )
    cache = _object(usage.get("prompt_tokens_details"), "reply_cache")
    read = cache.get("cached_tokens")
    # Explicit cache controls are excluded, and preflight has excluded a write fee.
    write = cache.get("cache_write_tokens", 0)
    _require(_count(read, 0, prompt) and _count(write, 0, 0), "reply_cache")
    _zero_counts(
        {
            k: v
            for k, v in cache.items()
            if k not in {"cached_tokens", "cache_write_tokens"}
        },
        {"audio_tokens", "video_tokens"},
    )
    details = usage.get("completion_tokens_details")
    reasoning = None
    if details is not None:
        details = _object(details, "reply_usage")
        reasoning = details.get("reasoning_tokens")
        _require(
            reasoning is None or _count(reasoning, 0, output - 1), "reply_reasoning"
        )
        _zero_counts(
            {k: v for k, v in details.items() if k != "reasoning_tokens"},
            {
                "audio_tokens",
                "accepted_prediction_tokens",
                "rejected_prediction_tokens",
            },
        )
    for tool_field in ("server_tool_use", "server_tool_use_details"):
        if usage.get(tool_field) is not None:
            _zero_counts(
                _object(usage[tool_field], "reply_usage"), {"web_search_requests"}
            )
    costs = usage.get("cost_details")
    if costs is not None:
        costs = _object(costs, "reply_cost")
        _require(
            costs.keys()
            <= {
                "upstream_inference_cost",
                "upstream_inference_prompt_cost",
                "upstream_inference_completions_cost",
            }
            and all(v is None or _amount(v, "reply_cost") == 0 for v in costs.values()),
            "unknown_charge_fields",
        )
    cost = _amount(usage.get("cost"), "reply_cost")
    evidence.update(
        prompt_tokens=prompt,
        completion_tokens=output,
        cache_read_tokens=read,
        cache_write_tokens=write,
        chat_cost_usd=format(cost, "f"),
    )
    safe_usage = {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": total,
        "prompt_tokens_details": {"cached_tokens": read},
    }
    if reasoning is not None:
        safe_usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return safe_usage, cost


def _check_chat(prepared, pin, raw, evidence):
    _require(
        raw.keys()
        <= {
            "id",
            "object",
            "model",
            "provider",
            "created",
            "choices",
            "usage",
            "service_tier",
            "system_fingerprint",
            "openrouter_metadata",
            "streamed",
        }
        and raw.get("object") == "chat.completion"
        and raw.get("provider") == pin.provider
        and raw.get("model") in (prepared.model, pin.canonical)
        and raw.get("service_tier") in (None, "default")
        and _count(raw.get("created"), 1, 2**63 - 1),
        "reply_identity",
    )
    metadata = raw.get("openrouter_metadata")
    if metadata is not None:
        metadata = _object(metadata, "reply_metadata")
        _require(metadata.get("is_byok", False) is False, "reply_byok")
    stream_flags = [
        src["streamed"] for src in (raw, metadata or {}) if "streamed" in src
    ]
    _require(all(type(flag) is bool for flag in stream_flags), "reply_stream_metadata")
    evidence["chat_metadata_streamed"] = any(stream_flags) if stream_flags else None
    choices = raw.get("choices")
    _require(type(choices) is list and len(choices) == 1, "reply_choices")
    choice = _object(choices[0], "reply_choices")
    _require(
        choice.keys()
        <= {"index", "finish_reason", "native_finish_reason", "message", "logprobs"}
        and _count(choice.get("index"), 0, 0)
        and choice.get("finish_reason") == "stop"
        and choice.get("logprobs") is None,
        "reply_finish",
    )
    msg = _object(choice.get("message"), "reply_message")
    _require(
        msg.keys()
        <= {
            "role",
            "content",
            "reasoning",
            "reasoning_content",
            "reasoning_details",
            "tool_calls",
            "function_call",
            "refusal",
            "annotations",
            "audio",
            "images",
        }
        and msg.get("role") == "assistant"
        and all(
            msg.get(k) is None or msg[k] == []
            for k in (
                "tool_calls",
                "function_call",
                "refusal",
                "annotations",
                "audio",
                "images",
            )
        ),
        "reply_message",
    )
    content = msg.get("content")
    _require(
        _text_size(content, "reply_text") <= MAX_RESPONSE_BYTES
        and bool(content.strip()),
        "reply_text",
    )
    usage, cost = _check_usage(prepared, raw.get("usage"), evidence)
    return {
        "id": raw["id"],
        "object": "chat.completion",
        "created": raw["created"],
        "model": prepared.model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": usage,
    }, cost


def _check_generation(
    prepared, pin, endpoint_id, reference, data, reply, chat_cost, evidence
):
    data = _object(data, "generation_shape")
    _require(data.get("id") == reference, "generation_id")
    streamed = data.get("streamed")
    evidence["provider_streamed"] = streamed if type(streamed) is bool else None
    attempts = data.get("provider_responses")
    evidence["provider_attempt_count"] = (
        len(attempts) if type(attempts) is list else None
    )
    _require(
        "error" not in data
        and data.get("provider_name") == pin.provider
        and data.get("model") in (prepared.model, pin.canonical),
        "generation_identity",
    )
    _require(data.get("is_byok") is False, "generation_byok")
    _require(
        data.get("finish_reason") == "stop" and data.get("cancelled") is False,
        "generation_finish",
    )
    _require(type(attempts) is list and len(attempts) == 1, "generation_attempt_count")
    attempt = _object(attempts[0], "generation_attempt")
    _require(
        _count(attempt.get("status"), 200, 200)
        and attempt.get("provider_name") == pin.provider
        and attempt.get("endpoint_id") == endpoint_id
        and attempt.get("model_permaslug") == pin.canonical
        and attempt.get("routed_service_tier") in (None, "default")
        and attempt.get("error") is None,
        "generation_attempt",
    )
    _require(attempt.get("is_byok") is False, "attempt_byok")
    evidence.update(provider_attempt_verified=True, no_byok=True)

    usage = reply["usage"]
    for side in ("prompt", "completion"):
        native = data.get(f"native_tokens_{side}")
        _require(_count(native, 1, MAX_CONTEXT), "generation_native_usage")
        evidence[f"native_{side}_tokens"] = native
        _require(native == usage[f"{side}_tokens"], "generation_native_usage")
        # OpenRouter's normalized counts can differ from the native billing basis.
        normalized = data.get(f"tokens_{side}")
        _require(
            normalized is None or _count(normalized), "generation_normalized_usage"
        )
        evidence[f"normalized_{side}_tokens"] = normalized
    cached = usage["prompt_tokens_details"]["cached_tokens"]
    native_cached = data.get("native_tokens_cached")
    _require(
        "native_tokens_cached" in data
        and (
            (native_cached is None and cached == 0)
            or (
                _count(native_cached, 0, usage["prompt_tokens"])
                and native_cached == cached
            )
        ),
        "generation_native_cache",
    )
    evidence["native_cached_tokens"] = native_cached
    native_reasoning = data.get("native_tokens_reasoning")
    chat_reasoning = usage.get("completion_tokens_details", {}).get("reasoning_tokens")
    if native_reasoning is not None:
        _require(
            _count(native_reasoning, 0, usage["completion_tokens"] - 1)
            and (chat_reasoning is None or chat_reasoning == native_reasoning),
            "generation_reasoning",
        )
    evidence["native_reasoning_tokens"] = native_reasoning

    _require(
        data.keys()
        <= {
            "id",
            "model",
            "provider_name",
            "finish_reason",
            "native_finish_reason",
            "cancelled",
            "streamed",
            "is_byok",
            "provider_responses",
            "tokens_prompt",
            "tokens_completion",
            "native_tokens_prompt",
            "native_tokens_completion",
            "native_tokens_cached",
            "native_tokens_reasoning",
            "total_cost",
            "usage",
            "cache_discount",
            "upstream_inference_cost",
            "num_media_prompt",
            "num_media_completion",
            "num_search_results",
            "num_audio_prompt",
            "app_id",
            "origin",
            "api_type",
            "external_user",
            "router",
            "generation_time",
            "latency",
            "moderation_latency",
            "created_at",
            "upstream_id",
        },
        "unknown_charge_fields",
    )
    _zero_counts(
        {
            k: data[k]
            for k in (
                "num_media_prompt",
                "num_media_completion",
                "num_search_results",
                "num_audio_prompt",
            )
            if k in data
        },
        {
            "num_media_prompt",
            "num_media_completion",
            "num_search_results",
            "num_audio_prompt",
        },
    )
    upstream_cost = data.get("upstream_inference_cost")
    _require(
        upstream_cost is None or _amount(upstream_cost, "generation_cost") == 0,
        "unknown_charge_fields",
    )
    inp, out, cache_rate = pin.nano
    expected = _usd(
        (usage["prompt_tokens"] - cached) * inp
        + usage["completion_tokens"] * out
        + cached * cache_rate
    )
    total_cost = _amount(data.get("total_cost"), "generation_cost")
    evidence.update(
        expected_cost_usd=format(expected, "f"),
        generation_cost_usd=format(total_cost, "f"),
    )
    discount = data.get("cache_discount")
    _require(
        discount is None
        or _amount(discount, "generation_cost")
        in (0, _usd(cached * (inp - cache_rate))),
        "unknown_charge_fields",
    )
    aggregate = data.get("usage")
    _require(
        (aggregate is None or _amount(aggregate, "generation_cost") == total_cost)
        and expected == total_cost == chat_cost
        and 0 < total_cost <= prepared.max_cost_usd,
        "charge_mismatch",
    )


def _call(operation, evidence, stage):
    try:
        return operation()
    except Exception as error:  # noqa: BLE001 - the transport may raise client-specific errors.
        # Exception messages and bodies can contain member text or credentials.
        status = getattr(error, "status", None)
        evidence[f"{stage}_http_status"] = status if _count(status, 100, 599) else None
        raise AdapterError(f"{stage}_unconfirmed") from None


def _get_generation(client, reference, evidence, sleep):
    for delay in (1, 2, 4, None):
        evidence["generation_get_calls"] += 1
        try:
            data = _call(lambda: client.generation(reference), evidence, "generation")
        except AdapterError:
            if evidence["generation_http_status"] != 404 or delay is None:
                raise
        else:
            evidence["generation_http_status"] = 200
            return data
        _call(lambda delay=delay: sleep(delay), evidence, "generation_wait")


def execute(
    prepared: PreparedRequest, client, *, endpoint_id: str, sleep=time.sleep
) -> Result:
    """Consume this handle and perform at most one chat POST.

    endpoint_id is the trusted deployment's OpenRouter endpoint ID for the
    selected pin, never a relay field. The endpoint list must uniquely match
    the pin and exact rates before POST. GET /generation proves the actual ID.
    Only 404 from that GET is polled, with bounded backoff.
    """
    _require(type(prepared) is PreparedRequest, "prepared_request")
    _require(
        type(endpoint_id) is str and _ENDPOINT_ID.fullmatch(endpoint_id),
        "endpoint_binding",
    )
    _require(prepared._used.acquire(blocking=False), "request_already_used")
    pin = _PINS[prepared.model]
    evidence = {
        "model": prepared.model,
        "pin": pin.slug,
        "provider": pin.provider,
        "outcome": "not_dispatched",
        "charge_state": "not_dispatched",
        "stream_requested": False,
        "complete_json": False,
        "complete_chat": False,
        "provider_streamed": None,
        "chat_metadata_streamed": None,
        "provider_attempt_count": None,
        "provider_attempt_verified": False,
        "post_calls": 0,
        "generation_get_calls": 0,
    }
    try:
        endpoint_data = _call(
            lambda: client.endpoint_data(prepared.model), evidence, "endpoint"
        )
        _preflight(endpoint_data, prepared, pin, endpoint_id)
        payload = _payload(prepared, pin)
        evidence.update(outcome="unknown_charge", charge_state="unknown", post_calls=1)
        raw = _call(lambda: client.chat(payload), evidence, "chat")
        evidence["chat_http_status"] = 200
        raw = _object(raw, "reply_shape")
        evidence["complete_json"] = True
        reference = raw.get("id")
        _require(type(reference) is str and _ID.fullmatch(reference), "reply_id")
        evidence["generation_id_sha256"] = sha256(reference.encode("ascii")).hexdigest()
        reply, cost = _check_chat(prepared, pin, raw, evidence)
        evidence["complete_chat"] = True
        data = _get_generation(client, reference, evidence, sleep)
        _check_generation(
            prepared, pin, endpoint_id, reference, data, reply, cost, evidence
        )
    except AdapterError as error:
        evidence["reason"] = str(error)
        return Result(None, evidence)

    evidence["charge_state"] = "verified_generation"
    if (
        evidence["provider_streamed"] is not False
        or evidence["chat_metadata_streamed"] is True
    ):
        evidence.update(
            outcome="review_required",
            reason=(
                "provider_streamed_metadata"
                if evidence["provider_streamed"] is True
                or evidence["chat_metadata_streamed"] is True
                else "provider_stream_metadata_missing"
            ),
        )
        return Result(None, evidence)
    evidence["outcome"] = "verified"
    return Result(reply, evidence)
