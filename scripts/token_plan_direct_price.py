"""Validate LiteLLM amount headers against the exact pinned usage tariff."""

import re
from decimal import Decimal

from token_plan_direct_contract import MAX_CONTEXT, MAX_OUTPUT, AdapterError

OPUS = "woowtech-ai-claude-opus-5-5"
SONNET = "woowtech-ai-claude-sonnet-5-5"
# svc203's single Vertex deployment: model_info.id woow-vertex-gemini-3-5-flash-01,
# litellm_params.model vertex_ai/gemini-3.5-flash (phase1/svc203 PACKAGE).
GEMINI = "gemini-3.5-flash"
DEPLOYMENTS = {
    OPUS: frozenset(
        (
            "7dbcfa8089213e53d5f44b2821930fe26956d3ad18dddc35db5584d74d32c13d",
            "fdb6ea4ca34317094c18b66f2f3520ff881bfea80eb0f93641742e59b512567e",
        )
    ),
    SONNET: frozenset(
        (
            "215558231fc33a046288329ec9abb7041d45efa69c0fc6b5e5f6c144ad3b3c33",
            "afe643b8a7e9abbca8fc47bd4227acab0eaa554004929055dcad2ee42c0ad6e4",
        )
    ),
    GEMINI: frozenset(
        ("a3d8b5d25ae8549dcaa9ea5e16a19de9e79aaf831a1c5b16eb9a91f3b33c2041",)
    ),
}
# x-litellm-model-name of the pinned deployment. Claude keeps its derived name.
MODEL_NAMES = {GEMINI: "vertex_ai/gemini-3.5-flash"}
# LiteLLM's built-in vertex_ai/gemini-3.5-flash tariff in nanoUSD/token: input,
# output (reasoning too) and cache read. It is the Odoo catalog's 930000, 5580000
# and 93000 quota per million (59.52, 357.12, 5.952 points) at 620 quota per nano.
_GEMINI_RATES = (1500, 9000, 150)


# Internal LiteLLM key charges only. Sonnet has no tariffs configured, and
# is permitted only in this staging profile when all four cost headers are zero.
def _match(value, expected):
    if type(value) is not str or not re.fullmatch(
        r"[0-9]{1,3}(?:\.[0-9]{1,32})?(?:[eE][+-]?[0-9]{1,2})?", value
    ):
        raise AdapterError("direct_amount")
    amount = Decimal(value)
    if amount not in expected:
        raise AdapterError("direct_charge")
    return float(amount)


def _usd(n):
    return Decimal(f"{n}e-9")


def validate_cost(model, usage, headers):
    if (
        type(model) is not str
        or model not in DEPLOYMENTS
        or type(usage) is not dict
        or type(headers) is not dict
        or headers.keys() != {"", "-original", "-input", "-output"}
    ):
        raise AdapterError("direct_headers")
    details = usage.get("prompt_tokens_details") or {}
    if type(details) is not dict:
        raise AdapterError("direct_cache")
    inp, out = usage.get("prompt_tokens"), usage.get("completion_tokens")
    cache = details.get("cached_tokens", usage.get("cache_read_input_tokens", 0))
    if not (
        all(type(v) is int for v in (inp, out, cache))
        and 0 <= cache <= inp <= MAX_CONTEXT
        and 0 <= out <= MAX_OUTPUT
        and inp + out <= MAX_CONTEXT
    ):
        raise AdapterError("direct_counts")
    rate_in, rate_out, rate_cache = (4000, 20000, 200) if model == OPUS else (0, 0, 0)
    if model == GEMINI:
        rate_in, rate_out, rate_cache = _GEMINI_RATES
    a = (inp - cache) * rate_in + cache * rate_cache
    b = out * rate_out
    # LiteLLM can split generated tokens into reasoning and text, sum their
    # binary64 prices, then sum input and output. Only accept exact replays.
    completion = usage.get("completion_tokens_details") or {}
    if type(completion) is not dict:
        raise AdapterError("direct_counts")
    reasoning = completion.get("reasoning_tokens", 0)
    if type(reasoning) is not int or not 0 <= reasoning <= out:
        raise AdapterError("direct_counts")

    def replay(n, m, first, second):
        return Decimal(str(n * float(_usd(first)) + m * float(_usd(second))))

    if model == GEMINI:
        return _gemini_cost(headers, inp, out, cache, reasoning, a, b, replay)
    input_value = _match(
        headers["-input"], {_usd(a), replay(inp - cache, cache, rate_in, rate_cache)}
    )
    output_value = _match(
        headers["-output"],
        {_usd(b), replay(out - reasoning, reasoning, rate_out, rate_out)},
    )
    totals = {_usd(a + b), Decimal(str(input_value + output_value))}
    _match(headers[""], totals)
    _match(headers["-original"], totals)
    return a + b


def _gemini_cost(headers, inp, out, cache, reasoning, a, b, replay):
    """LiteLLM 1.104.0 Vertex headers: input is the uncached part only.

    The stored prompt cost (text * input + cache * cache_read, in binary64)
    includes the cache read. The -input header subtracts the separately priced
    cache read again; the totals add the stored prompt and completion costs.
    """
    rate_in, rate_out, rate_cache = _GEMINI_RATES
    uncached = inp - cache
    prompt = uncached * float(_usd(rate_in)) + cache * float(_usd(rate_cache))
    read = cache * float(_usd(rate_cache))
    _match(
        headers["-input"],
        {_usd(uncached * rate_in), Decimal(str(prompt - read))},
    )
    output_value = _match(
        headers["-output"],
        {_usd(b), replay(out - reasoning, reasoning, rate_out, rate_out)},
    )
    totals = {_usd(a + b), Decimal(str(prompt + output_value))}
    _match(headers[""], totals)
    _match(headers["-original"], totals)
    return a + b
