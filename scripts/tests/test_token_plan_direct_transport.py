"""Offline regression tests for the direct LiteLLM transports and tariff."""

import json
import sys
import unittest
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_direct_client as client
import token_plan_direct_http as listener
import token_plan_direct_price as price
import token_plan_direct_wire as wire
from token_plan_direct_audit import ResponseEvidence
from token_plan_direct_contract import AdapterError, PreparedRequest, prepare_request

OPUS = "woowtech-ai-claude-opus-5-5"
SONNET = "woowtech-ai-claude-sonnet-5-5"
KEY = "sk-fixture-virtual-key-0001"
TOKEN = "synthetic-channel-bearer-only"
IP = "10.42.7.11"
REQUEST_ID = "a" * 32
DEPLOYMENTS = {OPUS: "fixture-opus-deployment", SONNET: "fixture-sonnet-deployment"}
COST = {
    "": "0.0001082",
    "-original": "0.0001082",
    "-input": "0.0000082",
    "-output": "0.0001",
}
REPLAY = {
    **COST,
    "": "0.00010820000000000001",
    "-original": "0.00010820000000000001",
    "-output": "0.00010000000000000002",
}
ZERO_COST = dict.fromkeys(COST, "0")


def digest(text):
    return sha256(text.encode("ascii")).hexdigest()


def request(model=OPUS, **overrides):
    return {
        "model": model,
        "messages": [{"role": "user", "content": "fixture"}],
        "max_tokens": 8,
        **overrides,
    }


def response(model=OPUS):
    return {
        "id": "chatcmpl-fixture-123",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "測試",
                    "reasoning_content": "discarded-private-text",
                },
            }
        ],
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 5,
            "total_tokens": 8,
            "prompt_tokens_details": {"cached_tokens": 1},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
    }


def response_headers(model=OPUS):
    costs = REPLAY if model == OPUS else ZERO_COST
    return {
        "x-litellm-model-group": model,
        "x-litellm-model-name": "anthropic/" + model.removeprefix("woowtech-ai-"),
        "x-litellm-model-id": DEPLOYMENTS[model],
        "x-litellm-attempted-retries": "0",
        "x-litellm-attempted-fallbacks": "0",
        **{
            "x-litellm-response-cost" + field: amount for field, amount in costs.items()
        },
    }


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def http_reply(body, headers=(), *, status=200, framing=True):
    fields = list(headers)
    if framing:
        fields.extend(
            (("Content-Type", "application/json"), ("Content-Length", str(len(body))))
        )
    return (
        f"HTTP/1.1 {status} Fixture\r\n".encode("ascii")
        + b"".join(f"{name}: {value}\r\n".encode("ascii") for name, value in fields)
        + b"Connection: close\r\n\r\n"
        + body
    )


def memory_socket(raw):
    sock = Mock()
    sock.makefile.return_value = BytesIO(raw)
    return sock


class PriceTests(unittest.TestCase):
    def test_exact_and_replayed_header_values_return_exact_integer_nano(self):
        usage = response()["usage"]
        for amounts in (COST, REPLAY, {**REPLAY, "": COST[""]}):
            with self.subTest(amounts=amounts):
                self.assertEqual(price.validate_cost(OPUS, usage, amounts), 108_200)
        legacy_cache = deepcopy(usage)
        del legacy_cache["prompt_tokens_details"]
        legacy_cache["cache_read_input_tokens"] = 1
        self.assertEqual(price.validate_cost(OPUS, legacy_cache, COST), 108_200)

    def test_rejects_near_replay_and_mismatched_component_charges(self):
        for field, value, code in (
            ("", "0.00010820000000000002", "direct_charge"),
            ("-original", "0.000108201", "direct_charge"),
            ("-input", "0.000008200000000000001", "direct_charge"),
            ("-output", "0.00010000000000000001", "direct_charge"),
            ("", " 0.0001082", "direct_amount"),
            ("", Decimal("0.0001082"), "direct_amount"),
            ("", "NaN", "direct_amount"),
        ):
            with (
                self.subTest(field=field, value=value),
                self.assertRaisesRegex(AdapterError, f"^{code}$"),
            ):
                price.validate_cost(OPUS, response()["usage"], {**REPLAY, field: value})

    def test_zero_sonnet_requires_all_four_amounts(self):
        usage = response(SONNET)["usage"]
        self.assertEqual(price.validate_cost(SONNET, usage, ZERO_COST), 0)
        for field in ZERO_COST:
            with self.subTest(field=field):
                with self.assertRaisesRegex(AdapterError, "^direct_charge$"):
                    price.validate_cost(SONNET, usage, {**ZERO_COST, field: "1e-9"})
                incomplete = ZERO_COST.copy()
                del incomplete[field]
                with self.assertRaisesRegex(AdapterError, "^direct_headers$"):
                    price.validate_cost(SONNET, usage, incomplete)

    def test_rejects_unpinned_models_and_bad_usage_counts(self):
        usage = response()["usage"]
        with self.assertRaisesRegex(AdapterError, "^direct_headers$"):
            price.validate_cost("unconfigured-alias", usage, COST)
        for extra, code in (
            ({"prompt_tokens": True}, "direct_counts"),
            ({"prompt_tokens": 8192}, "direct_counts"),
            ({"completion_tokens": 1025}, "direct_counts"),
            ({"prompt_tokens_details": {"cached_tokens": 4}}, "direct_counts"),
            ({"completion_tokens_details": {"reasoning_tokens": 6}}, "direct_counts"),
            ({"prompt_tokens_details": [1]}, "direct_cache"),
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(AdapterError, f"^{code}$"),
            ):
                price.validate_cost(OPUS, {**usage, **extra}, COST)


class WireTests(unittest.TestCase):
    @staticmethod
    def read(raw):
        with closing(wire._HTTPResponse(memory_socket(raw))) as reply:
            reply.begin()
            return wire._read(reply)

    def test_json_encoding_and_decimal_preserving_decode(self):
        self.assertEqual(wire._encode({"text": "測試"}), '{"text":"測試"}'.encode())
        self.assertEqual(
            wire._decode(b'{"amount":0.00010820000000000001}'),
            {"amount": Decimal("0.00010820000000000001")},
        )

    def test_refuses_ambiguous_json_and_bounds_requests(self):
        for raw, code in (
            (b'{"nested":{"cost":1,"cost":2}}', "response_json"),
            (b'{"cost":Infinity}', "response_json"),
            (b'{"text":"\xff"}', "response_json"),
            (b"{} {}", "response_json"),
            (b"[" * 65 + b"]" * 65, "response_json"),
            (b"[]", "response_shape"),
            (b'{"error":null}', "response_shape"),
        ):
            with (
                self.subTest(raw=raw),
                self.assertRaisesRegex(wire.Refused, f"^{code}$"),
            ):
                wire._decode(raw)
        for payload in ({1: "number key"}, {"float": float("nan")}):
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(wire.Refused, "^request_json$"),
            ):
                wire._encode(payload)
        with (
            patch.object(wire, "MAX_REQUEST_BYTES", 8),
            self.assertRaisesRegex(wire.Refused, "^request_size$"),
        ):
            wire._encode({"x": "測試"})

    def test_accepts_strict_length_and_chunked_framing(self):
        self.assertEqual(self.read(http_reply(b"{}")), b"{}")
        chunked = http_reply(
            b"2\r\n{}\r\n0\r\nX-Fixture: terminator\r\n\r\n",
            (
                ("Content-Type", 'application/json; charset="UTF-8"'),
                ("Transfer-Encoding", "chunked"),
            ),
            framing=False,
        )
        self.assertEqual(self.read(chunked), b"{}")

    def test_rejects_bad_status_media_encoding_and_framing(self):
        with self.assertRaisesRegex(wire.Refused, "^http_status$") as error:
            self.read(http_reply(b"{}", status=429))
        self.assertEqual(error.exception.status, 429)
        for headers, body, code in (
            (
                (("Content-Type", "text/event-stream"), ("Content-Length", "2")),
                b"{}",
                "response_media",
            ),
            (
                (("Content-Type", "application/json"), ("Content-Encoding", "gzip")),
                b"{}",
                "response_encoding",
            ),
            ((("Content-Type", "application/json"),), b"{}", "response_framing"),
            (
                (("Content-Type", "application/json"), ("Content-Length", "4")),
                b"{}",
                "response_framing",
            ),
            (
                (
                    ("Content-Type", "application/json"),
                    ("Transfer-Encoding", "chunked"),
                    ("Content-Length", "2"),
                ),
                b"2\r\n{}\r\n0\r\n\r\n",
                "response_framing",
            ),
            (
                (
                    ("Content-Type", "application/json"),
                    ("Transfer-Encoding", "chunked"),
                ),
                b"2\r\n{}\r\n0\r\n",
                "response_framing",
            ),
        ):
            with (
                self.subTest(headers=headers, body=body),
                self.assertRaisesRegex(wire.Refused, f"^{code}$"),
            ):
                self.read(http_reply(body, headers, framing=False))
        for name, value, code in (
            ("Content-Length", "2", "response_framing"),
            ("Content-Type", "application/json", "response_media"),
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(wire.Refused, f"^{code}$"),
            ):
                self.read(http_reply(b"{}", ((name, value),)))
        with (
            patch.object(wire, "MAX_RESPONSE_BYTES", 2),
            self.assertRaisesRegex(wire.Refused, "^response_size$"),
        ):
            self.read(http_reply(b"{ }"))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", digest(IP)))
        self.enterContext(
            patch.object(
                client,
                "DEPLOYMENTS",
                {model: {digest(dep)} for model, dep in DEPLOYMENTS.items()},
            )
        )
        self.transport = client.Client(IP, KEY, client._ALIAS)

    @contextmanager
    def connection(self, raw_reply, *, failure=None):
        sock = memory_socket(raw_reply)
        sock.connect.side_effect = failure
        with (
            patch.object(client.socket, "socket", return_value=sock) as sockets,
            patch.object(
                client.socket,
                "getaddrinfo",
                side_effect=AssertionError("DNS forbidden"),
            ),
            patch.object(client, "Timer") as timer,
        ):
            yield sock, timer
        sockets.assert_called_once()
        sock.connect.assert_called_once_with((IP, 4000))
        sock.close.assert_called()

    def test_success_from_real_wire_parser_for_each_alias(self):
        for model, cost in ((OPUS, 108_200), (SONNET, 0)):
            data = response(model)
            incoming = http_reply(encoded(data), response_headers(model).items())
            prepared = prepare_request(request(model))
            with self.subTest(model=model), self.connection(incoming) as (sock, timer):
                reply, evidence = self.transport.complete(prepared)
                outbound = b"".join(
                    call.args[0] for call in sock.sendall.call_args_list
                )
                head, body = outbound.split(b"\r\n\r\n", 1)
                self.assertTrue(
                    head.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
                )
                self.assertIn(b"Accept-Encoding: identity", head)
                self.assertEqual(json.loads(body), prepared.payload())
                self.assertIs(json.loads(body)["disable_fallbacks"], True)
                self.assertEqual(json.loads(body)["num_retries"], 0)
                timer.return_value.start.assert_called_once()
                timer.return_value.cancel.assert_called_once()
            self.assertEqual(reply["model"], model)
            self.assertEqual(
                reply["choices"][0]["message"], {"role": "assistant", "content": "測試"}
            )
            self.assertEqual(
                evidence,
                ResponseEvidence(
                    request_id_sha256=digest(data["id"]),
                    model=model,
                    provider="anthropic",
                    deployment_id_sha256=digest(DEPLOYMENTS[model]),
                    input_tokens=3,
                    output_tokens=5,
                    cost_nano=cost,
                    non_billed=(cost == 0),
                    full_json=True,
                    stream=False,
                    retries=0,
                    fallbacks=0,
                ),
            )

    def test_header_conflicts_and_bad_body_never_retry(self):
        cases = (
            ({"x-litellm-attempted-retries": "1"}, {}, "live_attempts"),
            ({"x-litellm-attempted-fallbacks": None}, {}, "live_attempts"),
            ({"x-litellm-model-group": SONNET}, {}, "direct_model"),
            (
                {"x-litellm-model-name": "openrouter/claude-opus-5-5"},
                {},
                "direct_model",
            ),
            ({"x-litellm-model-id": DEPLOYMENTS[SONNET]}, {}, "direct_deployment"),
            ({"x-litellm-response-cost-original": None}, {}, "direct_amount"),
            (
                {"x-litellm-response-cost": "0.00010820000000000002"},
                {},
                "direct_charge",
            ),
            ({}, {"object": "chat.completion.chunk"}, "response_identity"),
            ({}, {"model": SONNET}, "response_identity"),
            ({}, {"choices": []}, "response_choice"),
        )
        for headers, body, code in cases:
            with self.subTest(headers=headers, body=body):
                fields = {**response_headers(), **headers}
                incoming = http_reply(
                    encoded({**response(), **body}),
                    (
                        (name, value)
                        for name, value in fields.items()
                        if value is not None
                    ),
                )
                with self.connection(incoming) as (sock, timer):
                    with self.assertRaisesRegex(AdapterError, f"^{code}$"):
                        self.transport.complete(prepare_request(request()))
                    self.assertEqual(
                        sum(
                            call.args[0].startswith(b"POST ")
                            for call in sock.sendall.call_args_list
                        ),
                        1,
                    )
                    timer.return_value.cancel.assert_called_once()

    def test_transport_errors_are_sanitized_and_never_retry(self):
        for incoming in (
            http_reply(encoded(response()), response_headers().items(), status=307),
            http_reply(
                encoded(response()),
                [*response_headers().items(), ("x-litellm-model-id", "duplicate")],
            ),
            http_reply(
                b'{"error":"private upstream error"}', response_headers().items()
            ),
        ):
            with (
                self.subTest(size=len(incoming)),
                self.connection(incoming),
                self.assertRaisesRegex(AdapterError, "^live_transport$"),
            ):
                self.transport.complete(prepare_request(request()))
        with self.connection(b"", failure=TimeoutError("private connect error")) as (
            sock,
            timer,
        ):
            with self.assertRaisesRegex(AdapterError, "^live_transport$"):
                self.transport.complete(prepare_request(request()))
            sock.sendall.assert_not_called()
            timer.assert_not_called()

    def test_key_check_uses_read_only_wire_and_enforces_scope(self):
        info = {
            "key": digest(KEY),
            "info": {
                "key_alias": client._ALIAS,
                "models": [SONNET, OPUS],
                "rpm_limit": 6,
                "tpm_limit": 16384,
                "max_budget": "0.1",
                "expires": (
                    datetime.now(timezone.utc) + timedelta(hours=1)
                ).isoformat(),
                "spend": "0.0001082",
            },
        }
        with self.connection(http_reply(encoded(info))) as (sock, _):
            self.assertEqual(self.transport.check_key(), 108_200)
            sock.sendall.assert_called_once()
            outbound = sock.sendall.call_args.args[0]
            self.assertTrue(outbound.startswith(b"GET /key/info HTTP/1.1\r\n"))
            self.assertNotIn(b"Content-Type", outbound)
        for overrides, code in (
            ({"models": [OPUS, OPUS]}, "live_key_scope"),
            ({"fallbacks": [SONNET]}, "live_key_scope"),
            ({"num_retries": True}, "live_key_scope"),
            ({"blocked": True}, "live_key_scope"),
            ({"expires": "2099-01-01T00:00:00Z"}, "live_key_expiry"),
        ):
            data = {**info, "info": {**info["info"], **overrides}}
            with (
                self.subTest(overrides=overrides),
                patch.object(self.transport, "_call", return_value=(data, None)),
                self.assertRaisesRegex(AdapterError, f"^{code}$"),
            ):
                self.transport.check_key()

    def test_client_rejects_unpinned_inputs_before_network(self):
        for args, code in (
            (("lite.example", KEY, client._ALIAS), "live_service_ip"),
            (("10.42.7.12", KEY, client._ALIAS), "live_service_ip"),
            ((IP, "sk-or-fixture-rejected-000", client._ALIAS), "live_virtual_key"),
            ((IP, KEY, "other-alias"), "live_alias"),
        ):
            with (
                self.subTest(code=code),
                self.assertRaisesRegex(AdapterError, f"^{code}$"),
            ):
                client.Client(*args)
        with patch.object(self.transport, "_call") as call:
            with self.assertRaisesRegex(AdapterError, "^prepared_request$"):
                self.transport.complete(request())
            call.assert_not_called()

    def test_cumulative_replay_requires_exact_binary64_order(self):
        value = "6.000000000000001e-9"
        self.assertEqual(client.aggregate_nano(value, lambda: [1, 2, 3]), 6)
        self.assertEqual(
            client.aggregate_nano(
                "0.00037779999999999997", lambda: [108_200, 89_000, 180_600]
            ),
            377_800,
        )
        for actual, ordered in (
            (value, [3, 2, 1]),
            ("6.000000000000002e-9", [1, 2, 3]),
            (float(value), [1, 2, 3]),
        ):
            with (
                self.subTest(actual=actual, ordered=ordered),
                self.assertRaisesRegex(AdapterError, "^live_amount$"),
            ):
                client.aggregate_nano(actual, lambda history=ordered: history)

    def test_cumulative_replay_accepts_explicitly_zero_cost_receipts(self):
        # The service supplies ordered_costs(), including successful zero-cost Sonnet rows.
        self.assertEqual(
            client.aggregate_nano(
                "0.00037779999999999997", lambda: [108_200, 0, 89_000, 180_600]
            ),
            377_800,
        )


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.dispatch = Mock(return_value={"result": "fixture"})
        with patch.object(listener, "_StagingServer") as bind:
            listener.make_server(listener.POD_NETWORK, TOKEN, self.dispatch, port=0)
        address, self.handler = bind.call_args.args
        self.assertEqual(address, ("0.0.0.0", 0))

    def send(
        self,
        *,
        peer=IP,
        method="POST",
        path="/v1/chat/completions",
        body=None,
        changes=None,
        extras=(),
    ):
        body = encoded(request()) if body is None else body
        headers = {
            "Host": "token-plan-direct",
            "Authorization": "Bearer " + TOKEN,
            "X-Token-Plan-Request-Id": REQUEST_ID,
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            **(changes or {}),
        }
        frame = (
            f"{method} {path} HTTP/1.1\r\n".encode("ascii")
            + b"".join(
                f"{key}: {val}\r\n".encode("ascii")
                for key, val in headers.items()
                if val is not None
            )
            + b"".join(item + b"\r\n" for item in extras)
            + b"\r\n"
            + body
        )
        sock = memory_socket(frame)
        self.handler(sock, (peer, 12345), Mock())
        sock.settimeout.assert_called_once_with(listener.IO_TIMEOUT)
        response_bytes = b"".join(call.args[0] for call in sock.sendall.call_args_list)
        head, payload = response_bytes.split(b"\r\n\r\n", 1)
        self.assertIn(b"Connection: close", head)
        return int(head.split(b" ", 2)[1]), json.loads(payload)

    def test_dispatches_prepared_request_once_and_blocks_replay(self):
        self.assertEqual(self.send(), (200, {"result": "fixture"}))
        self.assertEqual(self.send(), (409, {"error": {"code": "duplicate"}}))
        self.dispatch.assert_called_once()
        identifier, prepared = self.dispatch.call_args.args
        self.assertEqual(identifier, REQUEST_ID)
        self.assertIsInstance(prepared, PreparedRequest)
        self.assertEqual(prepared.payload()["model"], OPUS)

    def test_rejects_route_peer_auth_framing_and_unsupported_body_before_dispatch(self):
        for params, status, code in (
            ({"peer": "10.43.7.12"}, 403, "peer"),
            ({"path": listener.PATH + "?extra=1"}, 404, "route"),
            ({"method": "GET"}, 405, "method"),
            ({"changes": {"Host": None}}, 400, "headers"),
            ({"extras": (b"Authorization: duplicate",)}, 401, "authorization"),
            ({"changes": {"Authorization": "Bearer wrong"}}, 401, "authorization"),
            ({"changes": {"X-Token-Plan-Request-Id": "A" * 32}}, 403, "request_id"),
            ({"extras": (b"\tcontinued",)}, 400, "headers"),
            ({"extras": (b"Expect: 100-continue",)}, 400, "headers"),
            ({"extras": (b"Transfer-Encoding: chunked",)}, 400, "headers"),
            ({"extras": (b"Content-Length: 1",)}, 400, "headers"),
            ({"changes": {"Content-Type": "text/event-stream"}}, 415, "content_type"),
            ({"changes": {"Content-Encoding": "gzip"}}, 415, "content_type"),
            ({"changes": {"Content-Length": "1048577"}}, 413, "body_size"),
            ({"changes": {"Content-Length": "999"}, "body": b"{}"}, 400, "request"),
            ({"body": encoded(request(stream=True))}, 400, "request"),
            ({"body": encoded(request("unconfigured-alias"))}, 400, "request"),
        ):
            with self.subTest(params=params):
                self.assertEqual(
                    self.send(**params), (status, {"error": {"code": code}})
                )
        self.dispatch.assert_not_called()
        self.assertEqual(self.send()[0], 200)

    def test_a_recreated_relay_pod_with_a_new_address_is_still_served(self):
        # The relay pod was 10.42.0.141 and comes back elsewhere after a
        # restart. Identity is the NetworkPolicy plus the bearer, not the IP.
        for i, peer in enumerate(("10.42.0.141", "10.42.3.200", "10.42.255.254")):
            with self.subTest(peer=peer):
                self.assertEqual(
                    self.send(
                        peer=peer, changes={"X-Token-Plan-Request-Id": f"{i:032x}"}
                    ),
                    (200, {"result": "fixture"}),
                )
        self.assertEqual(self.dispatch.call_count, 3)

    def test_any_pod_address_still_needs_the_exact_channel_bearer(self):
        for peer in ("10.42.0.141", "10.42.3.200"):
            for changes, extras in (
                ({"Authorization": None}, ()),
                ({"Authorization": "Bearer wrong"}, ()),
                ({"Authorization": TOKEN}, ()),
                ({"Authorization": "bearer " + TOKEN}, ()),
                ({"Authorization": "Bearer " + TOKEN + " "}, ()),
                ({}, (b"Authorization: Bearer " + TOKEN.encode("ascii"),)),
            ):
                with self.subTest(peer=peer, changes=changes, extras=extras):
                    self.assertEqual(
                        self.send(peer=peer, changes=changes, extras=extras),
                        (401, {"error": {"code": "authorization"}}),
                    )
        self.dispatch.assert_not_called()

    def test_sources_outside_the_pod_network_are_refused_before_auth(self):
        for peer in (
            "10.43.103.206",
            "10.41.255.255",
            "10.43.0.0",
            "192.168.1.20",
            "127.0.0.1",
            "0.0.0.0",
            "::ffff:10.42.0.141",
            "not-an-address",
        ):
            for changes in ({}, {"Authorization": "Bearer wrong"}):
                with self.subTest(peer=peer, changes=changes):
                    self.assertEqual(
                        self.send(peer=peer, changes=changes),
                        (403, {"error": {"code": "peer"}}),
                    )
        self.dispatch.assert_not_called()

    def test_node_addresses_inside_the_pod_network_are_refused_even_with_the_bearer(
        self,
    ):
        # k3s NetworkPolicy admits the bridge's own node: kubelet probes and any
        # hostNetwork process arrive from its cni0 gateway (x.y.N.1). Remote
        # node hosts use flannel.1 (x.y.N.0). Neither may face the bearer alone.
        for i, peer in enumerate(
            (
                "10.42.3.1",
                "10.42.3.0",
                "10.42.3.255",
                "10.42.0.1",
                "10.42.0.0",
                "10.42.1.1",
                "10.42.2.1",
                "10.42.255.1",
                "10.42.255.255",
            )
        ):
            for changes in (
                {"X-Token-Plan-Request-Id": f"{i:032x}"},
                {"X-Token-Plan-Request-Id": f"{i:032x}", "Authorization": None},
            ):
                with self.subTest(peer=peer, changes=changes):
                    self.assertEqual(
                        self.send(peer=peer, changes=changes),
                        (403, {"error": {"code": "peer"}}),
                    )
        self.dispatch.assert_not_called()

    def test_pod_addresses_next_to_node_addresses_are_still_served(self):
        for i, peer in enumerate(("10.42.3.2", "10.42.3.254", "10.42.0.2")):
            with self.subTest(peer=peer):
                self.assertEqual(
                    self.send(
                        peer=peer, changes={"X-Token-Plan-Request-Id": f"{i:032x}"}
                    ),
                    (200, {"result": "fixture"}),
                )
        self.assertEqual(self.dispatch.call_count, 3)

    def test_listener_accepts_only_the_whole_pod_network_as_sources(self):
        self.assertEqual(listener.POD_NETWORK, "10.42.0.0/16")
        for sources in (
            "10.42.0.141",
            "10.42.0.141/32",
            "10.42.0.0/24",
            "10.42.0.0/17",
            "10.0.0.0/8",
            "10.42.1.0/16",
            "0.0.0.0/0",
            "10.043.0.0/16",
            " 10.42.0.0/16",
            "",
            None,
            ["10.42.0.0/16"],
        ):
            with (
                self.subTest(sources=sources),
                patch.object(listener, "_StagingServer") as bind,
                self.assertRaisesRegex(ValueError, "^invalid staging sources$"),
            ):
                listener.make_server(sources, TOKEN, self.dispatch, port=0)
            bind.assert_not_called()

    def test_dispatch_failure_is_sanitized_and_request_id_is_consumed(self):
        self.dispatch.side_effect = TimeoutError("private dispatch error")
        self.assertEqual(self.send(), (502, {"error": {"code": "dispatch_failed"}}))
        self.assertEqual(self.send(), (409, {"error": {"code": "duplicate"}}))
        self.dispatch.assert_called_once()

    def test_unserializable_and_oversize_dispatch_replies_fail_closed(self):
        for i, reply in enumerate(([], {"value": float("nan")}, {"value": "x" * 64})):
            self.dispatch.return_value = reply
            with (
                self.subTest(reply=reply),
                patch.object(listener, "MAX_RESPONSE_BYTES", 32),
            ):
                result = self.send(changes={"X-Token-Plan-Request-Id": f"{i:032x}"})
                self.assertEqual(result, (502, {"error": {"code": "dispatch_failed"}}))
        self.assertEqual(self.dispatch.call_count, 3)


if __name__ == "__main__":
    unittest.main()
