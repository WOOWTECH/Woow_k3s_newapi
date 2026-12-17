"""Bounded operator check. Never settles a member request or issues a DebitEvidence.

One staging-only credential, one fixed prompt and a caller-provided durable
claim made before POST. The configured hostname stays outside the public repo.
MCP records must come from an independent management client on the same key.
"""

import re
import ssl
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPException
from time import monotonic

import token_plan_http as http
from token_plan_adapter import _PINS, AdapterError
from token_plan_litellm import build_request, validate_response

_HOST_DIGEST = "18550a1af04ed09989acd0efba727a678443befad583df9b171ac48cbc08fc6d"
_LIMIT = Decimal("0.03")
_DIGEST = re.compile("[a-f0-9]{64}")
_PROMPT = "Answer with YES."


def _check(ok, code):
    if not ok:
        raise AdapterError(code)


def _money(value):
    _check(
        type(value) in (str, Decimal, int)
        and re.fullmatch(
            r"[0-9]{1,10}(?:\.[0-9]{1,20})?(?:[eE][+-]?[0-9]{1,2})?", str(value)
        ),
        "pilot_amount",
    )
    v = Decimal(value)
    _check(0 <= v <= _LIMIT and v * 10**9 == int(v * 10**9), "pilot_amount")
    return int(v * 10**9)


def _cost(model, prompt, completion, cached):
    _check(
        type(model) is str
        and model in _PINS
        and type(prompt) is int
        and type(completion) is int
        and type(cached) is int
        and 1 <= prompt <= 256
        and 1 <= completion <= _limit(model)
        and 0 <= cached <= prompt,
        "pilot_usage",
    )
    a, b, c = _PINS[model].nano
    return (prompt - cached) * a + completion * b + cached * c


def _limit(model):
    return 8 if _PINS[model].reasoning_disabled else 256


def spend_rows(records, *, expected_key_digest):
    """Project a scoped MCP result immediately. Never retain raw request or key data."""
    _check(
        type(expected_key_digest) is str
        and _DIGEST.fullmatch(expected_key_digest)
        and type(records) is list
        and 1 <= len(records) <= 3,
        "pilot_scope",
    )
    rows = []
    for item in records:
        _check(
            type(item) is dict
            and item.get("api_key") == expected_key_digest
            and type(item.get("request_id")) is str
            and re.fullmatch(r"gen-[A-Za-z0-9-]{1,124}", item["request_id"])
            and type(item.get("model")) is str,
            "pilot_identity",
        )
        model = item["model"].removeprefix("openrouter/")
        _check(
            model in _PINS
            and item.get("model_group") == model
            and item.get("custom_llm_provider") == "openrouter"
            and (
                item.get("cache_hit") is False
                or item.get("cache_hit") in ("False", "false", "None")
            )
            and (item.get("stream") is None or item.get("stream") is False),
            "pilot_route",
        )
        rows.append(
            {
                "rid": sha256(item["request_id"].encode("ascii")).hexdigest(),
                "model": model,
                "openrouter": True,
                "group_match": True,
                "cache_hit": None if item["cache_hit"] == "None" else False,
                "stream": item.get("stream"),
                "spend": item.get("spend"),
                "inp": item.get("prompt_tokens"),
                "out": item.get("completion_tokens"),
                "total": item.get("total_tokens"),
            }
        )
    return rows


def compare_batch(receipts, rows, *, before_nano, after_nano):
    """Check already key-filtered MCP data for one exclusive, complete interval."""
    _check(
        type(rows) is list
        and type(receipts) is list
        and 1 <= len(rows) == len(receipts) <= 3
        and type(before_nano) is int
        and type(after_nano) is int
        and 0 <= before_nano < after_nano <= 30_000_000,
        "pilot_window",
    )
    pending = {}
    for x in receipts:
        _check(
            type(x) is dict
            and type(x.get("id_digest")) is str
            and _DIGEST.fullmatch(x["id_digest"])
            and x["id_digest"] not in pending,
            "pilot_id",
        )
        pending[x["id_digest"]] = x
    total = 0
    unknown_cache = 0
    unknown_stream = 0
    for r in rows:
        _check(
            type(r) is dict and type(r.get("rid")) is str and r["rid"] in pending,
            "pilot_id",
        )
        x = pending.pop(r["rid"])
        _check(
            r.get("model") == x.get("model")
            and r.get("openrouter") is True
            and r.get("group_match") is True
            and "cache_hit" in r
            and (r["cache_hit"] is False or r["cache_hit"] is None)
            and (r.get("stream") is None or r.get("stream") is False),
            "pilot_route",
        )
        n = _cost(x.get("model"), x.get("inp"), x.get("out"), x.get("cache"))
        _check(
            all(type(r.get(k)) is int and r[k] == x[k] for k in ("inp", "out"))
            and type(r.get("total")) is int
            and r["total"] == x["inp"] + x["out"],
            "pilot_counts",
        )
        _check(
            type(x.get("cost_nano")) is int
            and n == x["cost_nano"] == _money(r.get("spend")),
            "pilot_charge",
        )
        total += n
        unknown_cache += r["cache_hit"] is None
        unknown_stream += r.get("stream") is None
    _check(total == after_nano - before_nano, "pilot_delta")
    return {
        "requests": len(rows),
        "internal_nano": total,
        "independent_supplier_posting": False,
        "unknown_proxy_cache": unknown_cache,
        "unknown_stream_flag": unknown_stream,
    }


class StagingPilot:
    """Only a staging virtual key with the dedicated alias and budget may dispatch."""

    def __init__(self, host, key, alias):
        _check(
            type(host) is str
            and host.isascii()
            and sha256(host.encode()).hexdigest() == _HOST_DIGEST,
            "pilot_host",
        )
        _check(
            type(key) is str
            and re.fullmatch(r"sk-[A-Za-z0-9_.-]{16,100}", key)
            and not key.startswith("sk-or-"),
            "pilot_key",
        )
        _check(
            type(alias) is str
            and re.fullmatch("woow-token-plan-stg-[0-9]{4,10}", alias),
            "pilot_alias",
        )
        self._key = key
        self._alias = alias
        self._host = host

    def _call(self, body=None):
        paid = body is not None
        deadline = monotonic() + (20 if paid else 10)
        headers = {
            "Authorization": "Bearer " + self._key,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
            "Connection": "close",
            "User-Agent": "woow-token-plan-pilot/1",
        }
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_default_certs()

            class Connection(http._Connection):
                destination = self._host

            with closing(Connection(ctx, deadline)) as conn:
                try:
                    conn.set_debuglevel(0)
                    conn.request(
                        "POST" if paid else "GET",
                        "/v1/chat/completions" if paid else "/key/info",
                        body=body,
                        headers=headers,
                    )
                    with closing(conn.getresponse()) as response:
                        raw = http._read(response)
                        if paid:
                            for field in (
                                "x-litellm-attempted-retries",
                                "x-litellm-attempted-fallbacks",
                            ):
                                _check(
                                    http._header(response, field, "pilot_attempts")
                                    == "0",
                                    "pilot_attempts",
                                )
                            amount = _money(
                                http._header(
                                    response, "x-litellm-response-cost", "pilot_header"
                                )
                            )
                    http._remaining(deadline)
                finally:
                    conn.stop_timer()
        except (OSError, HTTPException):
            pass
        else:
            return http._decode(raw), amount if paid else None
        raise AdapterError("pilot_transport")

    def balance_used_nano(self):
        data, _ = self._call()
        k = data.get("info")
        _check(
            type(k) is dict
            and data.get("key") == sha256(self._key.encode()).hexdigest()
            and k.get("key_alias") == self._alias
            and type(k.get("models")) is list
            and all(type(x) is str for x in k["models"])
            and sorted(k["models"]) == sorted(_PINS)
            and k.get("max_budget") == _LIMIT
            and k.get("rpm_limit") == 6
            and k.get("tpm_limit") == 16384
            and (k.get("blocked") is None or k["blocked"] is False)
            and not any(
                k.get(v)
                for v in (
                    "aliases",
                    "config",
                    "budget_fallbacks",
                    "router_settings",
                    "auto_rotate",
                )
            )
            and k.get("budget_duration") is None
            and k.get("budget_reset_at") is None,
            "pilot_scope",
        )
        try:
            expires = datetime.fromisoformat(k["expires"].replace("Z", "+00:00"))
            remaining = (expires - datetime.now(timezone.utc)).total_seconds()
        except (AttributeError, TypeError, KeyError, ValueError, OverflowError):
            remaining = 0
        _check(60 < remaining <= 86400, "pilot_expiry")
        return _money(k.get("spend"))

    def probe(self, model, *, claim):
        _check(type(model) is str and model in _PINS, "pilot_model")
        limit = _limit(model)
        body = http._encode(
            build_request(model, [{"role": "user", "content": _PROMPT}], limit)
        )
        before = self.balance_used_nano()
        reserve = _cost(model, 256, limit, 0)
        _check(before + reserve <= 30_000_000, "pilot_budget")
        _check(claim(model, before, reserve) is True, "pilot_claim")
        data, amount = self._call(body)
        v = validate_response(model, data)
        _check(
            data["choices"][0]["message"]["content"].strip().rstrip(".").upper()
            == "YES",
            "pilot_answer",
        )
        p, c, h = v["prompt_tokens"], v["completion_tokens"], v["cache_read"]
        _check(
            data["usage"].get("is_byok") is False
            and _cost(model, p, c, h) == amount == _money(data["usage"].get("cost")),
            "pilot_price",
        )
        return {
            "id_digest": v["response_id_sha256"],
            "model": model,
            "inp": p,
            "out": c,
            "cache": h,
            "cost_nano": amount,
            "before_nano": before,
        }
