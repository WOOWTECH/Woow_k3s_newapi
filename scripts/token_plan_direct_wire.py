"""Bounded JSON and HTTP/1.1 framing for the private LiteLLM Service only."""

import json
import re
import socket
from decimal import Decimal, InvalidOperation
from http.client import HTTPResponse
from time import monotonic


class Refused(ValueError):
    def __init__(self, code, *, status=None):
        super().__init__(code)
        self.status = status


MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_DEPTH = 64
_JSON_MEDIA = re.compile(
    r'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?',
    re.IGNORECASE | re.ASCII,
)


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _interrupt(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _HTTPResponse(HTTPResponse):
    def _get_chunk_left(self):
        size = self.chunk_left
        if size:
            return size
        if size == 0 and self._safe_read(2) != b"\r\n":
            raise Refused("response_framing")
        line = self.fp.readline(8193)
        if len(line) > 8192 or not line.endswith(b"\r\n"):
            raise Refused("response_framing")
        count = line[:-2].partition(b";")[0]
        if not re.fullmatch(rb"[0-9a-fA-F]{1,16}", count):
            raise Refused("response_framing")
        size = int(count, 16)
        if size == 0:
            self._read_and_discard_trailer()
            self._close_conn()
            size = None
        self.chunk_left = size
        return size

    def _read_and_discard_trailer(self):
        # The stdlib default also accepts EOF here. Require the chunk terminator.
        for _ in range(100):
            line = self.fp.readline(8193)
            if line == b"\r\n":
                return
            if len(line) > 8192 or not line.endswith(b"\r\n"):
                break
        raise Refused("response_framing")


def _validate_keys(value, depth=0):
    if depth > _MAX_DEPTH:
        raise Refused("request_json")
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise Refused("request_json")
            _validate_keys(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_keys(item, depth + 1)


def _encode(payload):
    _validate_keys(payload)
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    body = bytearray()
    try:
        for piece in encoder.iterencode(payload):
            if len(piece) > MAX_REQUEST_BYTES - len(body):
                raise Refused("request_size")
            encoded = piece.encode("utf-8")
            if len(encoded) > MAX_REQUEST_BYTES - len(body):
                raise Refused("request_size")
            body.extend(encoded)
        return bytes(body)
    except Refused:
        raise
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    raise Refused("request_json")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Refused("response_json")
    return result


def _non_json_number(_value):
    raise Refused("response_json")


def _decode(raw):
    # Bound JSON nesting independently of the interpreter's recursion limit.
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in b"{[":
            depth += 1
            if depth > _MAX_DEPTH:
                raise Refused("response_json")
        elif byte in b"}]":
            depth -= 1

    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_non_json_number,
            object_pairs_hook=_unique,
        )
    except Refused:
        raise
    except (ValueError, InvalidOperation, RecursionError):
        pass
    else:
        if type(parsed) is not dict or "error" in parsed:
            raise Refused("response_shape")
        return parsed
    raise Refused("response_json")


def _header(response, name, failure):
    values = response.headers.get_all(name, [])
    if len(values) > 1:
        raise Refused(failure)
    return values[0].strip(" \t") if values else None


def _read(response):
    if response.status != 200:
        status = response.status
        raise Refused("http_status", status=status if 100 <= status <= 599 else None)
    media = _header(response, "Content-Type", "response_media")
    if media is None or not _JSON_MEDIA.fullmatch(media):
        raise Refused("response_media")
    encoding = _header(response, "Content-Encoding", "response_encoding")
    if encoding is not None and encoding.lower() != "identity":
        raise Refused("response_encoding")

    length = _header(response, "Content-Length", "response_framing")
    transfer = _header(response, "Transfer-Encoding", "response_framing")
    if transfer is not None:
        if transfer.lower() != "chunked" or length is not None or not response.chunked:
            raise Refused("response_framing")
    else:
        if length is None or not re.fullmatch(r"[0-9]{1,10}", length):
            raise Refused("response_framing")
        length = int(length)
        if length > MAX_RESPONSE_BYTES:
            raise Refused("response_size")
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise Refused("response_size")
    if length is not None and len(raw) != length:
        raise Refused("response_framing")
    return raw
