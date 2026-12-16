import json
import os
import ssl
import sys
import unittest
from decimal import Decimal
from http.client import IncompleteRead
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest.mock import Mock, patch

import token_plan_transport as transport
from token_plan_policy import (
    audit_generation,
    audit_reply,
    build_probe_request,
    check_key,
)
from token_plan_transport import OpenRouter, Refused

MODEL = "deepseek/deepseek-v4.1-flash"
MODELS = (MODEL, "z-ai/glm-5.3-flash", "minimax/minimax-m3")
FIXTURE_TOKEN = "synthetic-test-token"
RAW_ID = "gen-offline-fixture-001"
PAYLOAD = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "Reply OK."}],
    "max_tokens": 8,
}


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.socket = self.enterContext(
            patch(
                "socket.create_connection",
                side_effect=AssertionError("unexpected_socket"),
            )
        )
        self.https = self.enterContext(
            patch("token_plan_transport.HTTPSConnection", autospec=True)
        )
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value
        self.client = OpenRouter(FIXTURE_TOKEN)

    def mock_response(self, content, status=200, headers=None):
        return self.configure_response(
            self.response, content, status=status, headers=headers
        )

    def configure_response(self, response, content, status=200, headers=None):
        wire_headers = {"Content-Type": "application/json"}
        if headers:
            wire_headers.update(headers)
        response.status = status
        response.getheader.side_effect = wire_headers.get
        response.read.return_value = content
        return response

    def assert_refused(self, code, function, *args):
        with self.assertRaises(Refused) as caught:
            function(*args)
        self.assertEqual(caught.exception.args, (code,))
        self.assertIsNone(caught.exception.__context__)
        self.assertIsInstance(caught.exception, ValueError)

    def test_key_request_uses_verified_direct_tls(self):
        self.mock_response(
            b'{"data":{"limit":0.03,"count":1}}',
            headers={
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        with patch.dict(
            os.environ,
            {
                "HTTPS_PROXY": "http://unused.invalid:8080",
                "ALL_PROXY": "http://unused.invalid:8081",
                "SSLKEYLOGFILE": "/unused-fixture-tls-key-log",
            },
        ):
            data = self.client.key_info()
        self.assertIs(type(data["limit"]), Decimal)
        self.assertEqual(data["limit"], Decimal("0.03"))
        self.assertIs(type(data["count"]), int)
        self.https.assert_called_once()
        self.assertEqual(self.https.call_args.args, ("openrouter.ai",))
        options = self.https.call_args.kwargs
        self.assertGreater(options["timeout"], 0)
        self.assertTrue(options["context"].check_hostname)
        self.assertEqual(options["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNone(options["context"].keylog_filename)
        self.conn.set_debuglevel.assert_called_once_with(0)
        self.conn.request.assert_called_once_with(
            "GET",
            "/api/v1/key",
            body=None,
            headers={
                "Authorization": "Bearer " + FIXTURE_TOKEN,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )
        self.conn.close.assert_called_once()
        self.response.close.assert_called_once()
        self.socket.assert_not_called()

    def test_endpoint_and_generation_paths_are_fixed(self):
        self.mock_response(b'{"data":{"endpoints":[]}}')
        for model in MODELS:
            with self.subTest(model=model):
                self.assertEqual(self.client.endpoint_data(model), {"endpoints": []})
                self.assertEqual(
                    self.conn.request.call_args.args,
                    ("GET", f"/api/v1/models/{model}/endpoints"),
                )
        self.mock_response(b'{"data":{"total_cost":0.000001234567890123456789}}')
        self.assertEqual(
            self.client.generation(RAW_ID)["total_cost"],
            Decimal("0.000001234567890123456789"),
        )
        self.assertEqual(
            self.conn.request.call_args.args, ("GET", "/api/v1/generation?id=" + RAW_ID)
        )

    def test_chat_posts_json_once_and_returns_raw_object(self):
        self.mock_response(
            b'{"id":"gen-offline-fixture-001","usage":{"cost":0.000019}}'
        )
        reply = self.client.chat(PAYLOAD)
        self.assertEqual(reply, {"id": RAW_ID, "usage": {"cost": Decimal("0.000019")}})
        self.conn.request.assert_called_once()
        self.assertEqual(
            self.conn.request.call_args.args, ("POST", "/api/v1/chat/completions")
        )
        options = self.conn.request.call_args.kwargs
        self.assertIs(type(options["body"]), bytes)
        self.assertEqual(json.loads(options["body"]), PAYLOAD)
        self.assertEqual(options["headers"]["Content-Type"], "application/json")

    def test_transport_feeds_policy_with_mocked_vendor_responses(self):
        fixture = json.loads(
            Path(__file__).with_name("token_plan_provider.json").read_text()
        )
        responses = [
            self.configure_response(Mock(), json.dumps(fixture[name]).encode())
            for name in ("key", "chat", "generation")
        ]
        self.conn.getresponse.side_effect = responses
        balance = check_key(self.client.key_info(), trusted_binding=True)
        self.assertEqual(balance, Decimal("0.03"))
        request = build_probe_request(
            MODEL, "fixture-provider", {"prompt": "0.12", "completion": "0.40"}
        )
        chat = self.client.chat(request)
        self.assertIs(
            audit_generation(
                MODEL, self.client.generation(chat["id"]), audit_reply(MODEL, chat)
            ),
            True,
        )
        self.assertEqual(
            [call.args[0] for call in self.conn.request.call_args_list],
            ["GET", "POST", "GET"],
        )
        self.socket.assert_not_called()

    def test_rejects_invalid_key_model_generation_and_payload_before_io(self):
        for value in (None, "", "token\r\nInjected: yes", "token value", "x" * 257):
            self.assert_refused("key", OpenRouter, value)
        for model in (None, [], "other/model", MODEL + ":free", MODEL + "/../key"):
            self.assert_refused("model", self.client.endpoint_data, model)
            self.assert_refused("model", self.client.chat, {"model": model})
        for raw_id in ("gen-a&x=1", "../key", "gen-a\n", "gen-" + "a" * 125, None):
            self.assert_refused("generation_id", self.client.generation, raw_id)
        self.assert_refused("request_shape", self.client.chat, [])
        self.assert_refused(
            "request_shape", self.client.chat, dict(PAYLOAD, models=[MODEL])
        )
        self.assert_refused(
            "request_json", self.client.chat, dict(PAYLOAD, temperature=float("inf"))
        )
        self.assert_refused(
            "request_json", self.client.chat, dict(PAYLOAD, extra=object())
        )
        circular = dict(PAYLOAD)
        circular["extra"] = circular
        self.assert_refused("request_json", self.client.chat, circular)
        self.assert_refused(
            "request_size",
            self.client.chat,
            dict(PAYLOAD, extra="x" * transport._MAX_REQUEST_BYTES),
        )
        self.https.assert_not_called()

    def test_redirects_and_bad_status_are_closed_without_reading_or_resending(self):
        for status in (201, 302, 307, 308, 401, 429, 500):
            with self.subTest(status=status):
                self.conn.reset_mock()
                self.mock_response(
                    b"synthetic response detail",
                    status=status,
                    headers={"Location": "https://unused.invalid/redirect"},
                )
                self.assert_refused("http_status", self.client.chat, PAYLOAD)
                self.conn.request.assert_called_once()
                self.response.read.assert_not_called()
                self.response.close.assert_called_once()

    def test_generation_status_is_numeric_without_raw_response_and_has_get_timeout(
        self,
    ):
        self.mock_response(b"synthetic detail", status=404)
        with self.assertRaises(Refused) as caught:
            self.client.generation(RAW_ID)
        error = caught.exception
        self.assertEqual(error.args, ("http_status",))
        self.assertEqual(vars(error), {"status": 404})
        self.response.read.assert_not_called()
        self.conn.request.assert_called_once()
        self.assertEqual(self.https.call_args.kwargs["timeout"], 5)

    def test_key_lookup_timeout_does_not_retry(self):
        self.conn.getresponse.side_effect = TimeoutError("synthetic detail")
        self.assert_refused("transport", self.client.key_info)
        self.conn.request.assert_called_once()
        self.assertEqual(self.https.call_args.kwargs["timeout"], 5)

    def test_send_failure_and_read_failure_do_not_retry_post(self):
        self.conn.request.side_effect = ssl.SSLCertVerificationError(
            "synthetic transport detail"
        )
        self.assert_refused("transport", self.client.chat, PAYLOAD)
        self.conn.request.assert_called_once()
        self.conn.getresponse.assert_not_called()
        self.conn.close.assert_called_once()

        self.conn.reset_mock(side_effect=True)
        self.mock_response(b"")
        self.response.read.side_effect = IncompleteRead(b"synthetic partial response")
        self.assert_refused("transport", self.client.chat, PAYLOAD)
        self.conn.request.assert_called_once()
        self.response.close.assert_called_once()
        self.conn.close.assert_called_once()

    def test_bounds_and_rejects_ambiguous_framing(self):
        limit = transport._MAX_RESPONSE_BYTES
        cases = [
            (b"", {"Content-Length": str(limit + 1)}, "response_size", False),
            (b"", {"Content-Length": "1, 1"}, "response_framing", False),
            (b"", {"Content-Length": "+1"}, "response_framing", False),
            (b"", {"Transfer-Encoding": "gzip"}, "response_framing", False),
            (
                b"",
                {"Transfer-Encoding": "chunked", "Content-Length": "1"},
                "response_framing",
                False,
            ),
            (b"", {"Content-Length": "1"}, "response_framing", True),
            (b"x" * (limit + 1), {}, "response_size", True),
            (
                b"x" * (limit + 1),
                {"Transfer-Encoding": "chunked"},
                "response_size",
                True,
            ),
            (b"", {"Content-Encoding": "gzip"}, "response_encoding", False),
            (b"", {"Content-Type": "text/html"}, "response_media", False),
        ]
        for content, headers, code, reads in cases:
            with self.subTest(code=code, headers=headers):
                self.response.read.reset_mock()
                self.mock_response(content, headers=headers)
                self.assert_refused(code, self.client.key_info)
                if reads:
                    self.response.read.assert_called_once_with(limit + 1)
                else:
                    self.response.read.assert_not_called()

        base = b'{"data":{}}'
        self.mock_response(
            base.ljust(limit, b" "), headers={"Content-Length": str(limit)}
        )
        self.assertEqual(self.client.key_info(), {})

    def test_rejects_bad_json_without_surfacing_content(self):
        for content in (
            b"\xff",
            b'{"missing":',
            b'{"n":NaN}',
            b'{"n":Infinity}',
            b'{"n":-Infinity}',
            b'{"d":{"m":1,"m":2}}',
            b'{"n":1e999999999999999999999999999999}',
            b"[" * 2000 + b"]" * 2000,
        ):
            self.mock_response(content)
            self.assert_refused("response_json", self.client.chat, PAYLOAD)

    def test_response_depth_is_explicit_even_if_python_allows_deeper_json(self):
        for depth in (64, 2000):
            with self.subTest(depth=depth):
                self.mock_response(b'{"nested":' + b"[" * depth + b"]" * depth + b"}")
                self.assert_refused("response_json", self.client.chat, PAYLOAD)
        valid = {"brackets": 'a"\\[[[]]' * 75}
        self.mock_response(json.dumps(valid).encode())
        self.assertEqual(self.client.chat(PAYLOAD), valid)

    def test_rejects_invalid_envelopes_and_embedded_errors(self):
        for content in (
            b"null",
            b"[]",
            b'{"data":[]}',
            b'{"data":null}',
            b"{}",
            b'{"data":{"error":{"message":"synthetic detail"}}}',
            b'{"error":{"message":"synthetic detail"},"data":{}}',
        ):
            self.mock_response(content)
            self.assert_refused("response_shape", self.client.key_info)
        self.assert_refused("response_shape", self.client.chat, PAYLOAD)


if __name__ == "__main__":
    unittest.main()
