"""Reconcile LiteLLM-native chat responses with its dedicated-key ledger.

The evidence collector supplies a verified full JSON response projection and
an exhaustive spend projection for the same exclusive, initially unused key.
It resolves the native upstream identity and any ambiguous source fields
before constructing these records. This module performs no collection.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

_NANO_PER_USD = 1_000_000_000
_MAX_REPLAY_NANO = 100_000_000  # #61's bounded binary64 counter replay
_DIGEST = re.compile(r"[0-9a-f]{64}")
_USD = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,30})?(?:[eE][+-]?[0-9]{1,2})?")


class DirectAuditError(ValueError):
    """Reconciliation failed. Messages contain fixed codes only."""


@dataclass(frozen=True, slots=True, repr=False)
class ResponseEvidence:
    """Immutable response projection, including pricing and transport evidence.

    Both digests are lowercase SHA256 hex of the original UTF-8 identifiers.
    non_billed attests that the selected deployment is explicitly priced
    at zero. cache_hit is about the proxy response cache.
    """

    request_id_sha256: str
    model: str
    provider: str
    deployment_id_sha256: str
    input_tokens: int
    output_tokens: int
    cost_nano: int
    non_billed: bool
    full_json: bool
    stream: bool
    retries: int
    fallbacks: int
    cache_hit: bool | None = None


@dataclass(frozen=True, slots=True, repr=False)
class SpendEntry:
    """One row from the dedicated-key-filtered LiteLLM spend projection.

    cost_nano is an unambiguous exact nano USD charge. The collector rejects
    conflicting source fields and normalizes missing or null MCP flags to None.
    """

    request_id_sha256: str
    model: str
    provider: str
    deployment_id_sha256: str
    input_tokens: int
    output_tokens: int
    cost_nano: int
    stream: bool | None = None
    cache_hit: bool | None = None


def _require(condition, code):
    if not condition:
        raise DirectAuditError(code)


def _is_nonnegative_int(value):
    return type(value) is int and value >= 0


def _is_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _is_native_label(value):
    return (
        type(value) is str
        and bool(value)
        and value.isprintable()
        and value == value.strip()
        and "openrouter" not in value.casefold().split("/")
    )


def _validate_row(row):
    _require(_is_digest(row.request_id_sha256), "request_digest")
    _require(
        _is_native_label(row.model)
        and _is_native_label(row.provider)
        and _is_digest(row.deployment_id_sha256),
        "native_route",
    )
    _require(
        _is_nonnegative_int(row.input_tokens)
        and _is_nonnegative_int(row.output_tokens),
        "usage",
    )
    _require(_is_nonnegative_int(row.cost_nano), "charge")
    _require(row.cache_hit is None or row.cache_hit is False, "proxy_cache")


def _check_after_usd(value, responses, total):
    if type(value) is int:
        _require(value * _NANO_PER_USD == total, "after_balance")
        return
    _require(type(value) in (str, Decimal), "after_balance")
    _require(_USD.fullmatch(str(value)), "after_balance")
    observed = Decimal(value)
    numerator, denominator = observed.as_integer_ratio()
    exact, remainder = divmod(numerator * _NANO_PER_USD, denominator)
    if remainder == 0:
        _require(exact == total, "after_balance")
        return

    _require(total <= _MAX_REPLAY_NANO, "after_balance")
    replay = 0.0
    for response in responses:
        replay += response.cost_nano / _NANO_PER_USD
    _require(Decimal(str(replay)) == observed, "after_balance")


def reconcile_native_spend(
    responses: tuple[ResponseEvidence, ...] | list[ResponseEvidence],
    spend_entries: tuple[SpendEntry, ...] | list[SpendEntry],
    *,
    before_nano: int,
    after_nano: int | None = None,
    after_spend_usd: int | str | Decimal | None = None,
) -> dict[str, int | bool]:
    """Validate a complete nonempty interval and return identifier-free totals.

    Pass exactly one after balance, as integer nano USD or a lossless USD
    value (int, str or Decimal). For cumulative replay, supply responses in
    the known counter posting order. Spend entries can arrive in any order.
    A partial counter replay cannot reconcile the interval.
    """
    _require(type(before_nano) is int and before_nano == 0, "before_balance")
    _require((after_nano is None) != (after_spend_usd is None), "after_balance")
    _require(
        type(responses) in (tuple, list) and type(spend_entries) in (tuple, list),
        "batch",
    )
    responses = tuple(responses)
    spend_entries = tuple(spend_entries)
    _require(0 < len(responses) == len(spend_entries), "batch")
    pending = {}
    total = 0
    for response in responses:
        _require(type(response) is ResponseEvidence, "response_evidence")
        _validate_row(response)
        _require(response.request_id_sha256 not in pending, "duplicate_response")
        _require(
            response.full_json is True
            and response.stream is False
            and type(response.retries) is int
            and response.retries == 0
            and type(response.fallbacks) is int
            and response.fallbacks == 0,
            "response_transport",
        )
        _require(
            type(response.non_billed) is bool
            and response.non_billed == (response.cost_nano == 0),
            "pricing",
        )
        pending[response.request_id_sha256] = response
        total += response.cost_nano

    unknown_stream = 0
    unknown_cache = 0
    for entry in spend_entries:
        _require(type(entry) is SpendEntry, "spend_entry")
        _validate_row(entry)
        response = pending.pop(entry.request_id_sha256, None)
        _require(response is not None, "unexpected_or_duplicate_spend")
        _require(
            (entry.model, entry.provider, entry.deployment_id_sha256)
            == (response.model, response.provider, response.deployment_id_sha256),
            "route_mismatch",
        )
        _require(
            (entry.input_tokens, entry.output_tokens)
            == (response.input_tokens, response.output_tokens),
            "usage_mismatch",
        )
        _require(entry.cost_nano == response.cost_nano, "charge_mismatch")
        _require(entry.stream is False or entry.stream is None, "spend_stream")
        unknown_stream += entry.stream is None
        unknown_cache += entry.cache_hit is None

    if after_nano is None:
        _check_after_usd(after_spend_usd, responses, total)
    else:
        _require(type(after_nano) is int and after_nano == total, "after_balance")

    return {
        "requests": len(responses),
        "internal_nano": total,
        "unknown_stream_flag": unknown_stream,
        "unknown_proxy_cache": unknown_cache,
        "independent_supplier_posting": False,
    }
