"""Exercise the actual stdlib HTTP parser with in-memory sockets and a mock ledger."""

import json
import sys
import unittest
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_plan_admission import AdmissionError, Decision
from token_plan_gateway import PATH, REQUEST_ID_HEADER, make_handler

TOKEN = "offline-bound-channel-token"
BINDING = "offline-dedicated-binding"
REQUEST_ID = "acbd1234acbd1234acbd1234acbd1234"
TRUSTED_PEER = ("192.0.2.10", 12345)
OTHER_PEER = ("192.0.2.20", 12345)
ENDPOINTS = {
    "deepseek/deepseek-v4.1-flash": "fixture-wafer",
    "z-ai/glm-5.3-flash": "fixture-zai",
    "minimax/minimax-m3": "fixture-minimax",
}
MODEL = "deepseek/deepseek-v4.1-flash"
BODY = {
    "model": MODEL,
    "max_tokens": 8,
    "stream": False,
    "messages": [{"role": "user", "content": "不寫入紀錄的假提示"}],
}


class MemorySocket:
    def __init__(self, data, *, disconnect=False):
        self.input = BytesIO(data)
        self.output = bytearray()
        self.timeout = None
        self.disconnect = disconnect

    def settimeout(self, timeout):
        self.timeout = timeout

    def makefile(self, mode, *_args):
        assert mode == "rb"
        return self.input

    def sendall(self, data):
        if self.disconnect:
            raise BrokenPipeError
        self.output.extend(data)


def settled(logical_id=REQUEST_ID, model=MODEL):
    generation = "gen-mock-chat"
    return Decision(
        "settled",
        sha256(b"logical-request\x00" + logical_id.encode()).hexdigest(),
        generation_sha256=sha256(generation.encode()).hexdigest(),
        charged_nano=8,
        reply={
            "id": generation,
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "離線回答"},
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 1},
            },
        },
    )


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Mock(spec=["run"])
        self.ledger.run.return_value = settled()
        self.client = Mock()
        self.meters = []

        def new_meter():
            meter = Mock()
            self.meters.append(meter)
            return meter

        self.meter_factory = Mock(side_effect=new_meter)
        self.trusted_peer = Mock(side_effect=lambda address: address == TRUSTED_PEER)
        self.handler = self.make()
        self.socket = None

    def make(self, **overrides):
        args = {
            "ledger": self.ledger,
            "client": self.client,
            "meter_factory": self.meter_factory,
            "binding": BINDING,
            "endpoint_ids": ENDPOINTS,
            "channel_token": TOKEN,
            "trusted_peer": self.trusted_peer,
        }
        args.update(overrides)
        return make_handler(**args)

    def exchange(
        self,
        *,
        body=BODY,
        peer=TRUSTED_PEER,
        headers=(),
        remove=(),
        path=PATH,
        method="POST",
        handler=None,
        disconnect=False,
        tail=b"",
    ):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        defaults = [
            (
                "Host",
                "token-plan-adapter.new-api-token-plan-stg.svc.cluster.local:8080",
            ),
            ("Authorization", "Bearer " + TOKEN),
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            (REQUEST_ID_HEADER, REQUEST_ID),
        ]
        combined = [(k, v) for k, v in defaults if k.lower() not in remove] + list(
            headers
        )
        wire = f"{method} {path} HTTP/1.1\r\n".encode()
        wire += (
            b"".join(f"{k}: {v}\r\n".encode() for k, v in combined)
            + b"\r\n"
            + body
            + tail
        )
        self.socket = MemorySocket(wire, disconnect=disconnect)
        (handler or self.handler)(self.socket, peer, object())
        if disconnect:
            return None
        self.assertTrue(self.socket.output)
        head, payload = bytes(self.socket.output).split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        code = int(lines[0].split()[1])
        parts = dict(line.lower().split(": ", 1) for line in lines[1:])
        self.assertEqual(parts["connection"], "close")
        self.assertEqual(parts["content-type"], "application/json")
        self.assertEqual(parts["cache-control"], "no-store")
        self.assertNotIn("retry-after", parts)
        self.assertNotIn(REQUEST_ID_HEADER.lower(), parts)
        self.assertEqual(int(parts["content-length"]), len(payload))
        return code, json.loads(payload)

    def rejected(self, status, reason, **options):
        code, response = self.exchange(**options)
        self.assertEqual(code, status)
        self.assertEqual(set(response), {"error"})
        self.assertEqual(response["error"]["code"], reason)
        for private in (TOKEN, BINDING, REQUEST_ID, "離線回答", "假提示"):
            self.assertNotIn(private, repr(response))
        return response

    def test_success_forwards_exact_logical_id_and_model_pin_only_to_ledger(self):
        code, reply = self.exchange()
        self.assertEqual(code, 200)
        self.assertEqual(reply, settled().reply)
        self.assertEqual(self.socket.timeout, 5)
        self.trusted_peer.assert_called_once_with(TRUSTED_PEER)
        self.ledger.run.assert_called_once_with(
            BINDING,
            REQUEST_ID,
            BODY,
            self.client,
            endpoint_id="fixture-wafer",
            meter=self.meters[0],
        )
        self.meter_factory.assert_called_once_with()
        self.assertEqual(self.client.mock_calls, [])
        self.assertEqual(self.meters[0].mock_calls, [])

    def test_attestation_requires_exactly_one_lowercase_id_from_trusted_socket_peer(
        self,
    ):
        for remove, headers in (
            ((REQUEST_ID_HEADER.lower(),), ()),
            ((), ((REQUEST_ID_HEADER.lower(), REQUEST_ID),)),
            ((REQUEST_ID_HEADER.lower(),), ((REQUEST_ID_HEADER, REQUEST_ID.upper()),)),
            (
                (REQUEST_ID_HEADER.lower(),),
                ((REQUEST_ID_HEADER, REQUEST_ID + ", " + REQUEST_ID),),
            ),
            ((REQUEST_ID_HEADER.lower(),), ((REQUEST_ID_HEADER, REQUEST_ID[:-1]),)),
        ):
            with self.subTest(headers=headers):
                self.rejected(403, "attestation", remove=remove, headers=headers)
        self.rejected(
            403,
            "attestation",
            peer=OTHER_PEER,
            headers=(("X-Forwarded-For", TRUSTED_PEER[0]),),
        )
        self.trusted_peer.side_effect = RuntimeError("private network details")
        self.rejected(403, "attestation")
        self.ledger.run.assert_not_called()

    def test_auth_rejects_wrong_missing_duplicate_or_non_ascii_channel_token(self):
        self.rejected(401, "authorization", remove=("authorization",))
        self.rejected(
            401,
            "authorization",
            remove=("authorization",),
            headers=(("Authorization", "Bearer invalid"),),
        )
        self.rejected(
            401, "authorization", headers=(("authorization", "Bearer " + TOKEN),)
        )
        self.rejected(
            400,
            "headers",
            remove=("authorization",),
            headers=(("Authorization", "Bearer é"),),
        )
        self.ledger.run.assert_not_called()

    def test_raw_path_and_http_method(self):
        for path in (PATH + "?q=1", "/" + PATH, "http://adapter" + PATH, "/v1/models"):
            with self.subTest(path=path):
                self.rejected(404, "route", path=path)
        self.rejected(405, "method", method="GET")
        self.ledger.run.assert_not_called()

    def test_body_and_header_caps_before_any_admission(self):
        self.rejected(413, "body_size", handler=self.make(body_cap=32))
        self.rejected(
            413,
            "body_size",
            remove=("content-length",),
            headers=(("Content-Length", "9" * 1000),),
        )
        self.rejected(400, "headers", headers=(("X-Filler", "x" * 8192),))
        self.rejected(
            400,
            "request",
            remove=("content-length",),
            headers=(("Content-Length", "8192"),),
        )
        self.ledger.run.assert_not_called()

    def test_default_body_cap_accepts_exactly_one_mib(self):
        body = json.dumps(BODY, ensure_ascii=False).encode()
        # JSON whitespace exercises the wire cap independently of context limits.
        at_cap = body.ljust(1024 * 1024, b" ")
        self.assertEqual(self.exchange(body=at_cap)[0], 200)
        self.rejected(413, "body_size", body=at_cap + b" ")
        self.ledger.run.assert_called_once()

    def test_invalid_http_framing_is_rejected(self):
        for headers in (
            (("Content-Length", "1"),),
            (("Transfer-Encoding", "chunked"),),
            (("Expect", "100-continue"),),
            (("Trailer", "Content-Length"),),
            (("Host", "different"),),
        ):
            with self.subTest(headers=headers):
                self.rejected(400, "headers", headers=headers)
        self.rejected(400, "headers", remove=("content-length",))
        self.rejected(
            400,
            "headers",
            remove=("content-length",),
            headers=(("Content-Length", "+50"),),
        )
        self.rejected(415, "content_type", headers=(("Content-Encoding", "gzip"),))
        self.rejected(
            415,
            "content_type",
            remove=("content-type",),
            headers=(("Content-Type", "text/plain"),),
        )
        self.ledger.run.assert_not_called()

    def test_strict_json_and_invalid_message_roles(self):
        for data in (
            b"\xff",
            b"[]",
            b'{"a":NaN}',
            b'{"x":1,"x":2}',
            json.dumps(dict(BODY, id=REQUEST_ID)).encode(),
            json.dumps(dict(BODY, n=True)).encode(),
            json.dumps(dict(BODY, stream=True)).encode(),
            json.dumps(dict(BODY, model="unknown")).encode(),
        ):
            with self.subTest(data=data):
                self.rejected(400, "request", body=data)
        for role in ({}, [], "tool", "admin", True, None):
            with self.subTest(role=role):
                self.rejected(
                    400,
                    "request",
                    body=dict(BODY, messages=[{"role": role, "content": "sensitive"}]),
                )
        self.ledger.run.assert_not_called()

    def test_accepts_each_odoo_message_role_as_the_only_message(self):
        for role in ("system", "developer", "assistant", "user"):
            with self.subTest(role=role):
                body = dict(BODY, messages=[{"role": role, "content": "離線測試"}])
                self.assertEqual(self.exchange(body=body)[0], 200)
                self.assertEqual(self.ledger.run.call_args.args[2], body)
        self.assertEqual(self.ledger.run.call_count, 4)

    def test_plain_user_assistant_history_and_other_pinned_model(self):
        model = "z-ai/glm-5.3-flash"
        self.ledger.run.return_value = settled(model=model)
        body = dict(
            BODY,
            model=model,
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                {"role": "user", "content": "again"},
            ],
        )
        self.assertEqual(self.exchange(body=body)[0], 200)
        self.assertEqual(self.ledger.run.call_args.kwargs["endpoint_id"], "fixture-zai")

    def test_accounting_uncertainty_always_withholds_reply(self):
        reply = settled().reply
        for state in ("unknown", "review_held", "released", "in_flight"):
            with self.subTest(state=state):
                self.ledger.run.return_value = Decision(
                    state, "untrusted", "private reason", reply=reply
                )
                response = self.rejected(400, "delivery_blocked")
                self.assertNotIn("private reason", repr(response))
        self.ledger.run.side_effect = RuntimeError("private upstream credential")
        response = self.rejected(400, "delivery_blocked")
        self.assertNotIn("private upstream credential", repr(response))
        self.assertEqual(self.ledger.run.call_count, 5)

    def test_settlement_must_match_id_and_well_formed_json_reply(self):
        for change in (
            {"id": "gen-another-id"},
            {"id": {"json": "object"}},
            {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "system", "content": "sensitive"},
                    }
                ]
            },
            {"usage": dict(settled().reply["usage"], cost="private")},
        ):
            with self.subTest(change=change):
                candidate = settled()
                candidate.reply.update(change)
                self.ledger.run.return_value = candidate
                self.rejected(400, "delivery_blocked")
        self.ledger.run.return_value = settled(logical_id="2" * 32)
        self.rejected(400, "delivery_blocked")

    def test_same_handler_creates_distinct_meters_and_ledger_blocks_replay(self):
        used = set()
        paid = Mock()

        def run(_binding, logical_id, _body, _client, **_kwargs):
            if logical_id in used:
                raise AdmissionError("request_used")
            used.add(logical_id)
            paid()
            return settled(logical_id=logical_id)

        self.ledger.run.side_effect = run
        # Each exchange instantiates the same Handler class using the same
        # injected ledger. A write failure after settlement cannot re-dispatch.
        second_id = "2" * 32
        self.exchange(disconnect=True)
        self.assertEqual(
            self.exchange(
                remove=(REQUEST_ID_HEADER.lower(),),
                headers=((REQUEST_ID_HEADER, second_id),),
            )[0],
            200,
        )
        self.rejected(400, "delivery_blocked", body=dict(BODY, max_tokens=7))
        self.assertEqual(paid.call_count, 2)
        self.assertEqual(self.ledger.run.call_count, 3)
        self.assertEqual(self.meter_factory.call_count, 3)
        self.assertEqual(len({id(meter) for meter in self.meters}), 3)
        self.assertEqual(
            [call.kwargs["meter"] for call in self.ledger.run.call_args_list],
            self.meters,
        )
        self.assertEqual(used, {REQUEST_ID, second_id})

    def test_does_not_process_a_pipelined_second_request(self):
        self.assertEqual(
            self.exchange(tail=b"POST /v1/chat/completions HTTP/1.1\r\n\r\n")[0], 200
        )
        self.ledger.run.assert_called_once()

    def test_refuses_bad_configuration_and_uses_snapshot_of_pins(self):
        for options in (
            {"trusted_peer": None},
            {"meter_factory": None},
            {"endpoint_ids": {MODEL: "only-one"}},
            {"body_cap": True},
            {"channel_token": "short"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.make(**options)
        pins = ENDPOINTS.copy()
        handler = self.make(endpoint_ids=pins)
        pins[MODEL] = "bad-route"
        self.assertEqual(self.exchange(handler=handler)[0], 200)
        self.assertEqual(
            self.ledger.run.call_args.kwargs["endpoint_id"], "fixture-wafer"
        )


if __name__ == "__main__":
    unittest.main()
