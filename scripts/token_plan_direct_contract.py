"""Bounded text contract for the two dedicated LiteLLM aliases.

The caller owns transport, raw response limits, and parsing of the LiteLLM cost
header into integer nanoUSD. Prompt token totals include cached reads. A local
cost match checks the response's accounting arithmetic.
"""

import json
import re
from dataclasses import dataclass, field

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_CONTEXT = 8192
MAX_OUTPUT = 1024
_OPUS = "woowtech-ai-claude-opus-5-5"
_SONNET = "woowtech-ai-claude-sonnet-5-5"
# Each pair is the worst-case input and output reserve rate in nanoUSD/token.
# Opus includes the maximum cache write rate. Sonnet reserves at nominal rates.
_RESERVE_RATES = {_OPUS: (8000, 20_000), _SONNET: (3000, 15_000)}
_REQUEST_FIELDS = {
    "model",
    "messages",
    "max_tokens",
    "max_completion_tokens",
    "stream",
    "n",
}
_ROLES = {"system", "developer", "user", "assistant"}
_RESPONSE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_FINISH_REASONS = {"stop", "length", "content_filter"}
_METADATA = {"inference_geo", "speed", "service_tier"}
_USAGE_TOTALS = {"prompt_tokens", "completion_tokens", "total_tokens"}
_CACHE_READ = "cache_read_input_tokens"
_CACHE_WRITES = {"cache_creation_input_tokens", "cache_write_input_tokens"}
_NON_TEXT_MESSAGE = {
    "tool_calls",
    "function_call",
    "refusal",
    "audio",
}
_PRIVATE_MESSAGE = {
    "provider_specific_fields": dict,
    "thinking_blocks": list,
    "reasoning_content": str,
}
_PROMPT_ZERO = {
    "audio_tokens",
    "image_tokens",
    "video_tokens",
    "cache_creation_tokens",
    "cache_write_tokens",
}
_COMPLETION_ZERO = {
    "audio_tokens",
    "image_tokens",
    "video_tokens",
    "accepted_prediction_tokens",
    "rejected_prediction_tokens",
}


class AdapterError(ValueError):
    """Fixed contract error code containing no request or response data."""


class BilledRefusal(AdapterError):
    """A reply refused after LiteLLM billed it, with the verified receipt.

    The code is the refusal's; the receipt never appears in str() or args.
    """

    def __init__(self, code, receipt):
        super().__init__(code)
        self.receipt = receipt


def _require(condition, code):
    if not condition:
        raise AdapterError(code)


def _count(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _text_size(value, limit, code):
    _require(type(value) is str and len(value) <= limit, code)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise AdapterError(code) from None
    _require(size <= limit, code)
    return size


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs), "request_json")
    return value


def _reject_constant(_):
    raise AdapterError("request_json")


def _request(body):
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
    _require(type(body) is dict and body.keys() <= _REQUEST_FIELDS, "request_shape")
    model = body.get("model")
    _require(type(model) is str and model in _RESERVE_RATES, "model")
    _require(
        body.get("stream", False) is False and _count(body.get("n", 1), 1, 1),
        "request_mode",
    )
    _require(not {"max_tokens", "max_completion_tokens"} <= body.keys(), "output_limit")
    limit = body.get("max_tokens", body.get("max_completion_tokens", MAX_OUTPUT))
    _require(_count(limit, 1, MAX_OUTPUT), "output_limit")

    messages = body.get("messages")
    _require(type(messages) is list and 1 <= len(messages) <= 256, "messages")
    # Reserve four units for the assistant prefix and four plus the role bytes
    # per message, matching the Odoo text admission bound.
    remaining = MAX_CONTEXT - limit - 4
    validated = []
    for message in messages:
        _require(
            type(message) is dict and message.keys() == {"role", "content"}, "message"
        )
        role, content = message["role"], message["content"]
        _require(type(role) is str and role in _ROLES, "message_role")
        remaining -= 4 + len(role)
        remaining -= _text_size(content, remaining, "prompt_budget")
        validated.append((role, content))
    return model, limit, tuple(validated)


@dataclass(frozen=True, init=False)
class PreparedRequest:
    model: str
    max_output: int
    max_cost_nano: int
    _messages: tuple[tuple[str, str], ...] = field(repr=False)

    def __init__(self, body: bytes | dict):
        model, limit, messages = _request(body)
        input_rate, output_rate = _RESERVE_RATES[model]
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "max_output", limit)
        object.__setattr__(
            self,
            "max_cost_nano",
            (MAX_CONTEXT - limit) * input_rate + limit * output_rate,
        )
        object.__setattr__(self, "_messages", messages)

    def payload(self) -> dict:
        return {
            "model": self.model,
            "messages": [
                {"role": role, "content": text} for role, text in self._messages
            ],
            "max_tokens": self.max_output,
            "stream": False,
            "num_retries": 0,
            "disable_fallbacks": True,
        }


def prepare_request(body: bytes | dict) -> PreparedRequest:
    """Validate a nonstreaming text request and calculate its cost reserve."""
    return PreparedRequest(body)


def _metadata(row, fields):
    for name in fields & row.keys():
        value = row[name]
        if value is not None:
            _text_size(value, 128, "response_metadata")


def _zero_fields(row, names):
    for key in names & row.keys():
        _require(_count(row[key], 0, 0), "usage")


def _details(usage, name, metrics, zero_fields):
    details = usage.get(name)
    if details is None:
        return {}
    if (
        name == "prompt_tokens_details"
        and type(details) is dict
        and "cache_creation_token_details" in details
    ):
        # Native Anthropic may include the two cache windows even without a
        # write. Neither a new window nor a billed write has a member tariff.
        details = details.copy()
        windows = details.pop("cache_creation_token_details")
        expected = {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}
        _require(type(windows) is dict and windows.keys() == expected, "usage")
        _zero_fields(windows, expected)
    _require(
        type(details) is dict and details.keys() <= metrics.keys() | zero_fields,
        "usage",
    )
    _zero_fields(details, zero_fields)
    for key in metrics.keys() & details.keys():
        _require(_count(details[key], 0, metrics[key]), "usage")
    return details


def _usage(prepared, usage, all_reasoning=False):
    _require(
        type(usage) is dict
        and usage.keys()
        <= _USAGE_TOTALS
        | _METADATA
        | _CACHE_WRITES
        | {_CACHE_READ, "prompt_tokens_details", "completion_tokens_details"},
        "usage",
    )
    _metadata(usage, _METADATA)
    _zero_fields(usage, _CACHE_WRITES)
    prompt = usage.get("prompt_tokens")
    output = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    _require(
        _count(prompt, 1, MAX_CONTEXT)
        and _count(output, 1, prepared.max_output)
        and _count(total, 1, MAX_CONTEXT)
        and total == prompt + output,
        "usage",
    )
    prompt_details = _details(
        usage,
        "prompt_tokens_details",
        {"cached_tokens": prompt, "text_tokens": prompt},
        _PROMPT_ZERO,
    )
    completion_details = _details(
        usage,
        "completion_tokens_details",
        {"reasoning_tokens": output, "text_tokens": output},
        _COMPLETION_ZERO,
    )
    cached = prompt_details.get("cached_tokens", 0)
    if _CACHE_READ in usage:
        read = usage[_CACHE_READ]
        _require(
            _count(read, 0, prompt)
            and ("cached_tokens" not in prompt_details or cached == read),
            "usage",
        )
        cached = read
    reasoning = completion_details.get("reasoning_tokens", 0)
    # In a reply, only an empty "length" answer may be all reasoning. Billing
    # (verify_billing) accepts it always: LiteLLM caps its estimate at output.
    _require(
        reasoning + completion_details.get("text_tokens", 0) <= output
        and (reasoning < output or all_reasoning),
        "usage",
    )

    safe = {name: usage[name] for name in _USAGE_TOTALS}
    if _CACHE_READ in usage or "cached_tokens" in prompt_details:
        safe["prompt_tokens_details"] = {"cached_tokens": cached}
    if "reasoning_tokens" in completion_details:
        safe["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    expected_cost = 0
    if prepared.model == _OPUS:
        expected_cost = (prompt - cached) * 4000 + cached * 200 + output * 20_000
    return safe, expected_cost


def _private_json(value, remaining, depth=0):
    """Bound the discarded Anthropic JSON before serializing the envelope."""
    code = "response_metadata"
    _require(remaining > 0 and depth <= 16, code)
    remaining -= 1
    if type(value) is str:
        return remaining - _text_size(value, remaining, code)
    if type(value) is dict:
        _require(
            value.get("type")
            not in ("tool_use", "server_tool_use", "tool_call", "function_call")
            and value.get("tool_calls") is None
            and value.get("function_call") is None,
            "response_message",
        )
        for key, item in value.items():
            remaining -= _text_size(key, remaining, code)
            remaining = _private_json(item, remaining, depth + 1)
    elif type(value) is list:
        for item in value:
            remaining = _private_json(item, remaining, depth + 1)
    else:
        _require(
            value is None
            or type(value) in (bool, float)
            or _count(value, -(1 << 63), (1 << 63) - 1),
            code,
        )
    return remaining


def _check_response_size(raw):
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    remaining = MAX_RESPONSE_BYTES
    try:
        for part in encoder.iterencode(raw):
            remaining -= _text_size(part, remaining, "response_size")
    except (TypeError, ValueError, RecursionError):
        raise AdapterError("response_size") from None


def _identity(prepared, raw_dict):
    response_id = raw_dict.get("id")
    created = raw_dict.get("created")
    model, kind = raw_dict.get("model"), raw_dict.get("object")
    _require(
        type(response_id) is str
        and len(response_id) <= 200
        and _RESPONSE_ID.fullmatch(response_id) is not None
        and _count(created, 0, (1 << 63) - 1)
        and type(kind) is str
        and kind == "chat.completion"
        and type(model) is str
        and model == prepared.model,
        "response_identity",
    )
    return response_id, created


def verify_billing(
    prepared: PreparedRequest, raw_dict: dict, cost_nano: int
) -> tuple[str, dict]:
    """The billing half of validate_response: identity, usage and exact cost.

    LiteLLM bills before the text contract runs. When only the reply is bad,
    this half still verifies, so the caller can record the receipt and refuse
    the reply instead of leaving the hold pending and freezing serving. The
    reasoning/text split is a reply rule (Odoo's), not a billing rule.
    """
    _require(type(prepared) is PreparedRequest, "prepared_request")
    _require(_count(cost_nano, 0, prepared.max_cost_nano), "cost")
    _require(type(raw_dict) is dict, "response_shape")
    response_id, _ = _identity(prepared, raw_dict)
    usage, expected_cost = _usage(prepared, raw_dict.get("usage"), all_reasoning=True)
    _require(cost_nano == expected_cost, "cost")
    return response_id, usage


def validate_response(
    prepared: PreparedRequest, raw_dict: dict, cost_nano: int
) -> dict:
    """Verify LiteLLM usage and exact metered cost, then project an Odoo reply."""
    _require(type(prepared) is PreparedRequest, "prepared_request")
    _require(_count(cost_nano, 0, prepared.max_cost_nano), "cost")
    _require(
        type(raw_dict) is dict
        and raw_dict.keys()
        <= _METADATA
        | {
            "id",
            "object",
            "created",
            "model",
            "choices",
            "usage",
            "system_fingerprint",
        },
        "response_shape",
    )
    _metadata(raw_dict, _METADATA | {"system_fingerprint"})
    response_id, created = _identity(prepared, raw_dict)
    choices = raw_dict.get("choices")
    _require(type(choices) is list and len(choices) == 1, "response_choice")
    choice = choices[0]
    _require(
        type(choice) is dict
        and choice.keys() <= {"index", "message", "finish_reason", "logprobs"}
        and _count(choice.get("index"), 0, 0)
        and choice.get("logprobs") is None,
        "response_choice",
    )
    finish = choice.get("finish_reason")
    _require(type(finish) is str and finish in _FINISH_REASONS, "response_choice")
    message = choice.get("message")
    _require(
        type(message) is dict
        and message.keys()
        <= _NON_TEXT_MESSAGE | _PRIVATE_MESSAGE.keys() | {"role", "content"}
        and type(message.get("role")) is str
        and message["role"] == "assistant"
        and all(message.get(name) is None for name in _NON_TEXT_MESSAGE),
        "response_message",
    )
    content = message.get("content")
    # finish_reason "length" (normally the caller's output limit) can come with
    # no text at all: every output token was thinking. LiteLLM billed it, so it
    # is an empty answer rather than a refusal. Other empty answers are refused.
    truncated = finish == "length"
    if content is None and truncated:
        content = ""
    remaining = MAX_RESPONSE_BYTES - _text_size(
        content, MAX_RESPONSE_BYTES, "response_text"
    )
    _require(truncated or bool(content.strip()), "response_text")
    for name, expected_type in _PRIVATE_MESSAGE.items():
        value = message.get(name)
        if value is not None:
            _require(type(value) is expected_type, "response_metadata")
            remaining = _private_json(value, remaining)
    usage, expected_cost = _usage(
        prepared, raw_dict.get("usage"), all_reasoning=truncated and not content
    )
    _require(cost_nano == expected_cost, "cost")
    _check_response_size(raw_dict)
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": prepared.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish,
            }
        ],
        "usage": usage,
    }
