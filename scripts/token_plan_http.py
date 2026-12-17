"""Bounded, one-attempt JSON transport for the fixed OpenRouter HTTPS API."""

import json
import re
import socket
import ssl
from contextlib import closing, contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from queue import Empty, Queue
from threading import Thread, Timer
from time import monotonic
from urllib.parse import urlencode

try:
    # On the probe's import path, its 404 handler must see the same exception type.
    from token_plan_transport import Refused
except ModuleNotFoundError as exc:
    if exc.name != "token_plan_transport":
        raise

    class Refused(ValueError):
        """Fixed failure code with an optional upstream HTTP status."""

        def __init__(self, code, *, status=None):
            super().__init__(code)
            self.status = (
                status if code == "http_status" and type(status) is int else None
            )


__all__ = ["OpenRouter", "Refused"]

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_HOST = "openrouter.ai"
_PORT = 443
_PREFIX = "/api/v1"
_GET_TIMEOUT = 5
_POST_TIMEOUT = 15
_MAX_DEPTH = 64
_MODELS = frozenset(
    (
        "deepseek/deepseek-v4.1-flash",
        "z-ai/glm-5.3-flash",
        "minimax/minimax-m3",
    )
)
_ID = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_BEARER = re.compile(r"[A-Za-z0-9._~-]{1,256}")
_JSON_MEDIA = re.compile(
    r'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?',
    re.IGNORECASE | re.ASCII,
)


_DEADLINE = ContextVar("token_plan_supplier_deadline", default=None)


@contextmanager
def request_deadline(seconds):
    """Share a monotonic supplier cutoff across key, endpoints, chat and generation."""
    if type(seconds) is not int or not 1 <= seconds <= 35:
        raise ValueError("invalid_budget")
    stop = monotonic() + seconds
    prior = _DEADLINE.get()
    token = _DEADLINE.set(stop if prior is None else min(prior, stop))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _addresses(deadline, host=_HOST):
    # libc DNS has no per-call timeout. A late answer cannot open a connection.
    result = Queue(maxsize=1)

    def resolve():
        try:
            addresses = socket.getaddrinfo(host, _PORT, type=socket.SOCK_STREAM)
        except OSError:
            addresses = None
        result.put(addresses)

    Thread(target=resolve, daemon=True).start()
    try:
        addresses = result.get(timeout=_remaining(deadline))
    except Empty:
        raise TimeoutError from None
    if not addresses:
        raise OSError
    return addresses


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


class _Connection(HTTPSConnection):
    response_class = _HTTPResponse
    destination = _HOST

    def __init__(self, context, deadline):
        super().__init__(
            self.destination, port=_PORT, context=context, timeout=_remaining(deadline)
        )
        self.deadline = deadline
        self.timer = None

    def connect(self):
        for family, kind, protocol, _, address in _addresses(self.deadline, self.destination):
            with closing(socket.socket(family, kind, protocol)) as raw:
                try:
                    raw.settimeout(_remaining(self.deadline))
                    raw.connect(address)
                except OSError:
                    continue
                raw.settimeout(_remaining(self.deadline))
                self.sock = self._context.wrap_socket(raw, server_hostname=self.destination)
            # Buffered HTTP reads can span many socket reads. Interrupt the
            # stream at the deadline even if the peer keeps sending bytes.
            self.timer = Timer(_remaining(self.deadline), _interrupt, args=(self.sock,))
            self.timer.daemon = True
            self.timer.start()
            return
        raise OSError

    def stop_timer(self):
        if self.timer is not None:
            self.timer.cancel()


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


class OpenRouter:
    """Inject into token_plan_adapter.execute. The caller supplies the key."""

    def __init__(self, key):
        if type(key) is not str or not _BEARER.fullmatch(key):
            raise Refused("key")
        self._key = key

    def matches_key_label(self, label):
        if type(label) is not str or label.count("...") != 1:
            return False
        start, end = label.split("...")
        return bool(
            start and end and self._key.startswith(start) and self._key.endswith(end)
        )

    def key_data(self):
        return self._data("/key")

    key_info = key_data

    def endpoint_data(self, model):
        if type(model) is not str or model not in _MODELS:
            raise Refused("model")
        return self._data(f"/models/{model}/endpoints")

    def generation(self, raw_id):
        if type(raw_id) is not str or not _ID.fullmatch(raw_id):
            raise Refused("generation_id")
        return self._data("/generation?" + urlencode({"id": raw_id}))

    def chat(self, payload):
        if (
            type(payload) is not dict
            or "models" in payload
            or payload.get("stream", False) is not False
        ):
            raise Refused("request_shape")
        model = payload.get("model")
        if type(model) is not str or model not in _MODELS:
            raise Refused("model")
        return self._request("POST", "/chat/completions", _encode(payload))

    def _data(self, path):
        data = self._request("GET", path).get("data")
        if type(data) is not dict or "error" in data:
            raise Refused("response_shape")
        return data

    def _request(self, method, path, body=None):
        start = monotonic()
        deadline = start + (_GET_TIMEOUT if method == "GET" else _POST_TIMEOUT)
        stop = _DEADLINE.get()
        if stop is not None:
            # Keep the full POST timeout and a separate reconciliation window.
            # Never start a paid dispatch with only a few seconds left.
            if stop - start <= (20 if method == "POST" else 0):
                raise Refused("transport")
            deadline = min(deadline, stop)
        headers = {
            "Authorization": "Bearer " + self._key,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            # Construct the verifying context explicitly to avoid SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(_Connection(context, deadline)) as conn:
                try:
                    conn.set_debuglevel(0)
                    conn.request(method, _PREFIX + path, body=body, headers=headers)
                    with closing(conn.getresponse()) as response:
                        raw = _read(response)
                    _remaining(deadline)
                finally:
                    conn.stop_timer()
        except (HTTPException, OSError):
            pass
        else:
            return _decode(raw)
        raise Refused("transport")
