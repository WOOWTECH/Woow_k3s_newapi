"""Synchronous transport for the dedicated OpenRouter acceptance."""

import json
import re
import ssl
from contextlib import closing
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

if __package__:
    from .token_plan_policy import _ID, _MODELS
else:
    from token_plan_policy import _ID, _MODELS


__all__ = ["OpenRouter", "Refused"]

_HOST = "openrouter.ai"
_PREFIX = "/api/v1"
_GET_TIMEOUT_SECONDS = 5
_POST_TIMEOUT_SECONDS = 15
_MAX_REQUEST_BYTES = 16 * 1024
_MAX_RESPONSE_BYTES = 1024 * 1024
_BEARER = re.compile(r"[A-Za-z0-9._~-]{1,256}")


class Refused(ValueError):
    """A fixed failure code with an optional HTTP status."""

    def __init__(self, code, *, status=None):
        super().__init__(code)
        self.status = status if code == "http_status" and type(status) is int else None


def _check_model(model):
    if type(model) is not str or model not in _MODELS:
        raise Refused("model")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refused("response_json")
        result[key] = value
    return result


def _reject_constant(_value):
    raise Refused("response_json")


def _parse_fraction(text):
    value = Decimal(text)
    if not value.is_finite():
        raise Refused("response_json")
    return value


def _encode(payload):
    try:
        encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(
            "ascii"
        )
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    else:
        if len(encoded) > _MAX_REQUEST_BYTES:
            raise Refused("request_size")
        return encoded
    raise Refused("request_json")


def _check_depth(raw):
    # JSON decoders differ in recursion limits across Python releases. Count
    # only structural ASCII outside strings before the bounded JSON decode.
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                quoted = False
        elif byte == ord('"'):
            quoted = True
        elif byte in b"{[":
            depth += 1
            if depth > 64:
                raise Refused("response_json")
        elif byte in b"}]":
            depth -= 1


def _decode(raw):
    _check_depth(raw)
    try:
        result = json.loads(
            raw.decode("utf-8"),
            parse_float=_parse_fraction,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (UnicodeError, json.JSONDecodeError, InvalidOperation, RecursionError):
        pass
    except Refused:
        raise
    except ValueError:
        # Python can also reject an oversized integer during JSON decoding.
        pass
    else:
        if type(result) is not dict or "error" in result:
            raise Refused("response_shape")
        return result
    raise Refused("response_json")


def _read_response(response):
    if response.status != 200:
        raise Refused("http_status", status=response.status)
    media_type = (
        response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    )
    if media_type != "application/json":
        raise Refused("response_media")
    if response.getheader("Content-Encoding", "identity").strip().lower() != "identity":
        raise Refused("response_encoding")

    length = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    if transfer is not None and (
        transfer.strip().lower() != "chunked" or length is not None
    ):
        raise Refused("response_framing")
    if length is not None:
        length = length.strip()
        if not re.fullmatch(r"[0-9]{1,10}", length):
            raise Refused("response_framing")
        length = int(length)
        if length > _MAX_RESPONSE_BYTES:
            raise Refused("response_size")
    raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise Refused("response_size")
    if length is not None and len(raw) != length:
        raise Refused("response_framing")
    return raw


class OpenRouter:
    """Connect directly over verified TLS with one HTTP attempt per method call.

    The caller owns probe sequencing, eligibility and payload construction.
    JSON fractions are decoded as Decimal and JSON integers remain integers.
    """

    def __init__(self, key: str):
        if type(key) is not str or not _BEARER.fullmatch(key):
            raise Refused("key")
        self._key = key

    def matches_key_label(self, label) -> bool:
        if not isinstance(label, str) or label.count("...") != 1:
            return False
        start, end = label.split("...")
        return bool(
            start and end and self._key.startswith(start) and self._key.endswith(end)
        )

    def key_info(self) -> dict:
        return self._data("/key")

    def endpoint_data(self, model) -> dict:
        _check_model(model)
        return self._data(f"/models/{model}/endpoints")

    def chat(self, payload) -> dict:
        if type(payload) is not dict or "models" in payload:
            raise Refused("request_shape")
        _check_model(payload.get("model"))
        return self._request("POST", "/chat/completions", _encode(payload))

    def generation(self, raw_id) -> dict:
        if type(raw_id) is not str or not _ID.fullmatch(raw_id):
            raise Refused("generation_id")
        return self._data("/generation?" + urlencode({"id": raw_id}))

    def _data(self, path):
        envelope = self._request("GET", path)
        data = envelope.get("data")
        if type(data) is not dict or "error" in data:
            raise Refused("response_shape")
        return data

    def _request(self, method, path, body=None):
        headers = {
            "Authorization": "Bearer " + self._key,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        # http.client opens a direct socket and has no redirect handler.
        timeout = _GET_TIMEOUT_SECONDS if method == "GET" else _POST_TIMEOUT_SECONDS
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(
                HTTPSConnection(_HOST, timeout=timeout, context=context)
            ) as conn:
                conn.set_debuglevel(0)
                conn.request(method, _PREFIX + path, body=body, headers=headers)
                with closing(conn.getresponse()) as response:
                    raw = _read_response(response)
        except (HTTPException, OSError):
            pass
        else:
            return _decode(raw)
        raise Refused("transport")
