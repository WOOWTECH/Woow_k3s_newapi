"""Private rc.44 chat handler. Import with scripts on PYTHONPATH.

The owner supplies the bound supplier client, meter factory, registered
Admission, endpoint IDs, channel token and trusted-peer check. This module
does not create listeners, databases or clients. The client must not retry
paid requests. Admission provides durable, cross-worker replay protection.

The private Nginx edge must overwrite X-Token-Plan-Request-Id with its
32-character lowercase hex request ID. rc.44 forwards it over the dedicated
channel. No client may bypass that edge into the relay or the handler.
Authenticate the actual socket peer without forwarding headers. Across
separate Nginx requests the application owns logical-operation deduplication.
"""

import hmac
import json
import re
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
from types import MappingProxyType

import token_plan_adapter as adapter
import token_plan_admission as admission

PATH = "/v1/chat/completions"
REQUEST_ID_HEADER = "X-Token-Plan-Request-Id"
DEFAULT_BODY_CAP = adapter.MAX_REQUEST_BYTES
_HEADER_CAP = 8 * 1024
_MODELS = frozenset(
    (
        "deepseek/deepseek-v4.1-flash",
        "z-ai/glm-5.3-flash",
        "minimax/minimax-m3",
    )
)
_ID = re.compile(r"[0-9a-f]{32}")
_BINDING = re.compile(r"[A-Za-z0-9._:-]{16,128}")
_TOKEN = re.compile(r"[A-Za-z0-9._~-]{24,256}")
_ENDPOINT = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_GENERATION = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_JSON_MEDIA = re.compile(
    r'application/json(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?',
    re.IGNORECASE | re.ASCII,
)
_ERROR_MESSAGES = {
    "route": (404, "Unknown endpoint"),
    "method": (405, "Method not allowed"),
    "headers": (400, "Invalid request headers"),
    "authorization": (401, "Invalid channel authorization"),
    "attestation": (403, "Trusted request identity required"),
    "content_type": (415, "Expected uncompressed application/json"),
    "body_size": (413, "Request body exceeds limit"),
    "request": (400, "Invalid chat request"),
    "delivery_blocked": (400, "Completion unavailable for this operation"),
}


class _Denied(Exception):
    pass


def _valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _invalid_constant(_):
    raise ValueError("invalid JSON constant")


def _parsed_body(raw):
    try:
        body = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_constant,
        )
        prepared = adapter.prepare_request(body)
    except (ValueError, RecursionError):
        raise _Denied("request") from None
    return body, prepared.model


def _settled_reply(result, logical_id, model):
    # A result must index this exact admission and point at its billed
    # generation. The existing adapter owns sanitization of choices and usage.
    if type(result) is not admission.Decision or result.state != "settled":
        raise _Denied("delivery_blocked")
    expected_request = sha256(
        b"logical-request\x00" + logical_id.encode("ascii")
    ).hexdigest()
    if (
        result.request_sha256 != expected_request
        or type(result.charged_nano) is not int
        or result.charged_nano <= 0
    ):
        raise _Denied("delivery_blocked")
    reply = result.reply
    if (
        type(reply) is not dict
        or reply.keys() != {"id", "model", "object", "created", "choices", "usage"}
        or reply["model"] != model
        or reply["object"] != "chat.completion"
    ):
        raise _Denied("delivery_blocked")
    generation_id = reply["id"]
    if (
        type(generation_id) is not str
        or not _GENERATION.fullmatch(generation_id)
        or sha256(generation_id.encode("ascii")).hexdigest() != result.generation_sha256
    ):
        raise _Denied("delivery_blocked")
    choices = reply["choices"]
    if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
        raise _Denied("delivery_blocked")
    choice = choices[0]
    message = choice.get("message")
    usage = reply["usage"]
    if (
        choice.keys() != {"index", "finish_reason", "message"}
        or type(choice["index"]) is not int
        or choice["index"] != 0
        or choice["finish_reason"] != "stop"
        or type(message) is not dict
        or message.keys() != {"role", "content"}
        or message["role"] != "assistant"
        or type(message["content"]) is not str
        or type(reply["created"]) is not int
        or reply["created"] <= 0
        or type(usage) is not dict
        or not {
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "prompt_tokens_details",
        }
        <= usage.keys()
        or not usage.keys()
        <= {
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "prompt_tokens_details",
            "completion_tokens_details",
        }
    ):
        raise _Denied("delivery_blocked")
    prompt, output, total = (
        usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    )
    cache = usage["prompt_tokens_details"]
    if (
        not all(type(n) is int and n > 0 for n in (prompt, output, total))
        or total != prompt + output
        or type(cache) is not dict
        or cache.keys() != {"cached_tokens"}
        or type(cache["cached_tokens"]) is not int
        or not 0 <= cache["cached_tokens"] <= prompt
    ):
        raise _Denied("delivery_blocked")
    if "completion_tokens_details" in usage:
        details = usage["completion_tokens_details"]
        if (
            type(details) is not dict
            or details.keys() != {"reasoning_tokens"}
            or type(details["reasoning_tokens"]) is not int
            or not 0 <= details["reasoning_tokens"] < output
        ):
            raise _Denied("delivery_blocked")
    return reply


def make_handler(
    *,
    ledger,
    client,
    meter_factory,
    binding,
    endpoint_ids,
    channel_token,
    trusted_peer,
    body_cap=DEFAULT_BODY_CAP,
    io_timeout=5,
):
    """Build a stdlib handler class. Use a shared, persistent Admission ledger.

    ledger.run follows token_plan_admission.Admission.run. meter_factory()
    constructs one fresh meter per validated HTTP request without doing I/O.
    The three endpoint
    IDs are fixed trusted configuration and copied at construction. The
    trusted_peer(address) callback receives the transport's client_address
    and must return True only for the isolated relay. Use a
    private workload boundary with a raw header cap and an absolute deadline
    in addition to this handler's socket idle timeout.
    """
    if not (
        callable(getattr(ledger, "run", None))
        and callable(meter_factory)
        and isinstance(binding, str)
        and _BINDING.fullmatch(binding)
        and isinstance(channel_token, str)
        and _TOKEN.fullmatch(channel_token)
        and callable(trusted_peer)
        and type(body_cap) is int
        and 1 <= body_cap <= adapter.MAX_REQUEST_BYTES
        and type(io_timeout) in (float, int)
        and 0 < io_timeout <= 60
    ):
        raise ValueError("invalid gateway configuration")
    pins = MappingProxyType(dict(endpoint_ids))
    if pins.keys() != _MODELS or not all(
        isinstance(pin, str) and _ENDPOINT.fullmatch(pin) for pin in pins.values()
    ):
        raise ValueError("invalid endpoint bindings")
    expected_auth = "Bearer " + channel_token

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "TokenPlan"
        sys_version = ""

        def setup(self):
            self.request.settimeout(io_timeout)
            super().setup()

        def log_message(self, *_args):
            # The base implementation logs the raw request line.
            pass

        def send_error(self, code, message=None, explain=None):
            # Includes errors from stdlib parsing and unsupported verbs.
            if code == 501:
                self._reject("method")
            elif code in (414, 431):
                self._reject("headers")
            else:
                self._reject("request")

        def handle_expect_100(self):
            self._reject("headers")
            return False

        def _response(self, status, payload):
            self.close_connection = True
            try:
                self.send_response_only(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                if status == 405:
                    self.send_header("Allow", "POST")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
            except OSError:
                # The client may have disconnected after settlement.
                pass

        def _reject(self, reason):
            status, message = _ERROR_MESSAGES[reason]
            payload = json.dumps(
                {
                    "error": {
                        "message": message,
                        "type": (
                            "api_error"
                            if reason == "delivery_blocked"
                            else "invalid_request_error"
                        ),
                        "code": reason,
                    }
                },
                separators=(",", ":"),
            ).encode("ascii")
            self._response(status, payload)

        def _one(self, name, reason):
            values = self.headers.get_all(name, [])
            if len(values) != 1:
                raise _Denied(reason)
            return values[0]

        def _header_checks(self):
            if self.headers.defects:
                raise _Denied("headers")
            if self.request_version == "HTTP/1.1" and not self._one("Host", "headers"):
                raise _Denied("headers")
            total = 2
            for name, value in self.headers.raw_items():
                total += len(name) + len(value) + 4
                if (
                    total > _HEADER_CAP
                    or not value.isascii()
                    or any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in value)
                ):
                    raise _Denied("headers")
            if any(
                name in self.headers
                for name in ("Transfer-Encoding", "Trailer", "Expect")
            ):
                raise _Denied("headers")
            if self.headers.get_all("Content-Encoding", []) not in ([], ["identity"]):
                raise _Denied("content_type")
            if not _JSON_MEDIA.fullmatch(self._one("Content-Type", "content_type")):
                raise _Denied("content_type")
            auth = self._one("Authorization", "authorization")
            if not hmac.compare_digest(auth, expected_auth):
                raise _Denied("authorization")
            try:
                peer_ok = trusted_peer(self.client_address)
            except Exception:  # noqa: BLE001 - peer attestation failures deny dispatch.
                peer_ok = False
            logical_id = self._one(REQUEST_ID_HEADER, "attestation")
            if peer_ok is not True or not _valid_id(logical_id):
                raise _Denied("attestation")
            length = self._one("Content-Length", "headers")
            if not re.fullmatch(r"[1-9][0-9]*", length):
                raise _Denied("headers")
            if len(length) > len(str(body_cap)) or int(length) > body_cap:
                raise _Denied("body_size")
            return logical_id, int(length)

        def _completion(self):
            # BaseHTTPRequestHandler normalizes a target beginning with "//".
            # Check the raw request target too, before trusting the path.
            if self.requestline.split()[1] != PATH:
                raise _Denied("route")
            logical_id, length = self._header_checks()
            try:
                raw = self.rfile.read(length)
            except OSError:
                raise _Denied("request") from None
            if len(raw) != length:
                raise _Denied("request")
            body, model = _parsed_body(raw)
            try:
                result = ledger.run(
                    binding,
                    logical_id,
                    body,
                    client,
                    endpoint_id=pins[model],
                    meter=meter_factory(),
                )
                reply = _settled_reply(result, logical_id, model)
                payload = json.dumps(
                    reply, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
            except Exception:  # noqa: BLE001 - client errors can contain protected material.
                # Never expose exception text, upstream responses or the hold
                # state. A transport or ledger failure can follow a paid POST.
                raise _Denied("delivery_blocked") from None
            if len(payload) > adapter.MAX_RESPONSE_BYTES:
                raise _Denied("delivery_blocked")
            return payload

        def do_POST(self):
            try:
                payload = self._completion()
            except _Denied as error:
                self._reject(error.args[0])
            else:
                self._response(200, payload)

    return Handler
