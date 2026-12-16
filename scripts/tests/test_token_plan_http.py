"""Exercise the transport with synthetic HTTP bytes and mocked sockets only."""

import importlib.util
import io
import json
import socket
import ssl
import sys
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from http.client import RemoteDisconnected
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_http as transport

MODEL = "deepseek/deepseek-v4.1-flash"
PLACEHOLDER = "fixture-only"
JSON_HEADER = b"Content-Type: application/json\r\n"
INFRA = Path(__file__).resolve().parents[1]


def wire(body=b'{"data":{}}', *, status=b"200 OK", headers=JSON_HEADER, length=True):
    framing = b"Content-Length: %d\r\n" % len(body) if length else b""
    return b"HTTP/1.1 " + status + b"\r\n" + headers + framing + b"\r\n" + body


def response(raw):
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(raw)
    result = transport._HTTPResponse(sock)
    result.begin()
    return result


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS"))
        )
        self.enterContext(
            patch.object(socket, "socket", side_effect=AssertionError("socket"))
        )
        self.client = transport.OpenRouter(PLACEHOLDER)

    def mock_connection(self, *items):
        factory = self.enterContext(patch.object(transport, "_Connection"))
        conn = factory.return_value
        conn.getresponse.side_effect = [response(raw) for raw in items]
        return factory, conn

    def test_adapter_and_probe_methods_use_fixed_paths_and_decode_decimal(self):
        _, conn = self.mock_connection(
            wire(b'{"data":{"endpoints":[]}}'),
            wire(b'{"data":{"total_cost":0.000000001,"native_tokens_prompt":3}}'),
            wire(b'{"id":"gen-demo","usage":{"cost":1.2e-7}}'),
            wire(b'{"data":{"limit":0.03}}'),
            wire(b'{"data":{"limit":0.03}}'),
        )
        self.assertEqual(self.client.endpoint_data(MODEL), {"endpoints": []})
        gen = self.client.generation("gen-demo")
        self.assertEqual(gen["total_cost"], Decimal("0.000000001"))
        self.assertIs(type(gen["native_tokens_prompt"]), int)
        self.assertIs(
            type(self.client.chat({"model": MODEL})["usage"]["cost"]), Decimal
        )
        self.assertEqual(self.client.key_data(), self.client.key_info())
        self.assertTrue(self.client.matches_key_label("fixture...only"))
        self.assertFalse(self.client.matches_key_label("fixture...wrong"))
        self.assertEqual(
            [call.args for call in conn.request.call_args_list],
            [
                ("GET", "/api/v1/models/" + MODEL + "/endpoints"),
                ("GET", "/api/v1/generation?id=gen-demo"),
                ("POST", "/api/v1/chat/completions"),
                ("GET", "/api/v1/key"),
                ("GET", "/api/v1/key"),
            ],
        )
        headers = conn.request.call_args_list[2].kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer " + PLACEHOLDER)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Accept-Encoding"], "identity")

    def test_invalid_inputs_and_request_bytes_are_checked_before_connection(self):
        _, conn = self.mock_connection(wire(b"{}"))
        for action, code in (
            (lambda: transport.OpenRouter("invalid\r\nvalue"), "key"),
            (lambda: self.client.endpoint_data("https://elsewhere"), "model"),
            (lambda: self.client.generation("gen-test&other=1"), "generation_id"),
            (
                lambda: self.client.chat({"model": MODEL, "stream": True}),
                "request_shape",
            ),
            (
                lambda: self.client.chat({"model": MODEL, "models": [MODEL]}),
                "request_shape",
            ),
            (
                lambda: self.client.chat({"model": MODEL, "bad": {1: "x", "1": "y"}}),
                "request_json",
            ),
            (
                lambda: self.client.chat({"model": MODEL, "bad": float("nan")}),
                "request_json",
            ),
        ):
            with (
                self.subTest(code=code),
                self.assertRaisesRegex(transport.Refused, f"^{code}$"),
            ):
                action()
        overhead = len(transport._encode({"model": MODEL, "text": ""}))
        text = "é" * ((transport.MAX_REQUEST_BYTES - overhead) // 2)
        padding = "x" * ((transport.MAX_REQUEST_BYTES - overhead) % 2)
        with self.assertRaisesRegex(transport.Refused, "^request_size$"):
            self.client.chat({"model": MODEL, "text": text + padding + "x"})
        conn.request.assert_not_called()
        self.client.chat({"model": MODEL, "text": text + padding})
        self.assertEqual(
            len(conn.request.call_args.kwargs["body"]), transport.MAX_REQUEST_BYTES
        )

    def test_redirect_is_rejected_without_following_or_reading_body(self):
        factory, conn = self.mock_connection(
            wire(
                b"opaque provider text",
                status=b"307 Redirect",
                headers=JSON_HEADER + b"Location: https://elsewhere.invalid/\r\n",
            )
        )
        with self.assertRaisesRegex(transport.Refused, "^http_status$") as error:
            self.client.chat({"model": MODEL})
        self.assertEqual(error.exception.status, 307)
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(conn.request.call_count, 1)

    def test_failed_post_is_single_attempt_and_leaks_no_upstream_details(self):
        factory = self.enterContext(patch.object(transport, "_Connection"))
        conn = factory.return_value
        private_text = "sensitive-fixture-content"
        conn.getresponse.side_effect = RemoteDisconnected(private_text)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                self.client.chat(
                    {"model": MODEL, "messages": [{"content": private_text}]}
                )
            except transport.Refused as exc:
                diagnostic = "".join(traceback.format_exception(exc))
                self.assertEqual(str(exc), "transport")
                self.assertIsNone(exc.__context__)
            else:
                self.fail("expected a sanitized refusal")
        self.assertNotIn(private_text, diagnostic)
        self.assertNotIn(PLACEHOLDER, diagnostic)
        self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
        self.assertEqual(factory.call_count, 1)
        conn.request.assert_called_once()
        conn.close.assert_called_once()
        conn.stop_timer.assert_called_once()

    def test_strict_media_framing_and_json(self):
        cases = (
            (wire(headers=b"Content-Type: text/plain\r\n"), "response_media"),
            (wire(headers=JSON_HEADER * 2), "response_media"),
            (
                wire(headers=b"Content-Type: application/json; charset=latin1\r\n"),
                "response_media",
            ),
            (
                wire(headers=JSON_HEADER + b"Content-Encoding: gzip\r\n"),
                "response_encoding",
            ),
            (
                wire(headers=JSON_HEADER + b"Transfer-Encoding: chunked\r\n"),
                "response_framing",
            ),
            (wire(headers=JSON_HEADER + b"Content-Length: 11\r\n"), "response_framing"),
            (wire(length=False), "response_framing"),
            (wire(b'{"data":{"cost":1,"cost":2}}'), "response_json"),
            (wire(b'{"data":{"cost":NaN}}'), "response_json"),
            (wire(b'{"data":{"cost":1e9999999999999999999}}'), "response_json"),
            (wire(b'{"data":"\xff"}'), "response_json"),
            (wire(b'{"data":' + b"[" * 65 + b"0" + b"]" * 65 + b"}"), "response_json"),
            (wire(b'{"error":"opaque provider text"}'), "response_shape"),
        )
        for raw, code in cases:
            with (
                self.subTest(code=code),
                response(raw) as incoming,
                self.assertRaisesRegex(transport.Refused, f"^{code}$"),
            ):
                transport._decode(transport._read(incoming))
        with response(
            wire(headers=b'Content-Type: Application/JSON; charset="UTF-8"\r\n')
        ) as incoming:
            self.assertEqual(transport._decode(transport._read(incoming)), {"data": {}})

    def test_chunked_completion_and_response_cap(self):
        headers = JSON_HEADER + b"Transfer-Encoding: chunked\r\n"
        encoded = b'{"data":{}}'
        frame = b"%x\r\n" % len(encoded) + encoded
        with response(
            wire(frame + b"\r\n0\r\n\r\n", headers=headers, length=False)
        ) as incoming:
            self.assertEqual(transport._read(incoming), encoded)
        for ending in (b"\r\n0\r\n", b"XX0\r\n\r\n"):
            with (
                response(
                    wire(frame + ending, headers=headers, length=False)
                ) as incoming,
                self.assertRaisesRegex(transport.Refused, "^response_framing$"),
            ):
                transport._read(incoming)
        with patch.object(transport, "MAX_RESPONSE_BYTES", len(encoded)):
            extra = encoded + b" "
            for raw in (
                wire(extra),
                wire(
                    b"%x\r\n" % len(extra) + extra + b"\r\n0\r\n\r\n",
                    headers=headers,
                    length=False,
                ),
            ):
                with (
                    response(raw) as incoming,
                    self.assertRaisesRegex(transport.Refused, "^response_size$"),
                ):
                    transport._read(incoming)
            with response(wire(encoded)) as incoming:
                self.assertEqual(transport._read(incoming), encoded)

    def test_tls_hostname_and_deadline_watchdog_with_mock_socket(self):
        address = ("192.0.2.1", 443)
        raw, tls = Mock(), Mock()
        context = Mock()
        context.wrap_socket.return_value = tls
        with (
            patch.object(
                transport,
                "_addresses",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)],
            ),
            patch.object(socket, "socket", return_value=raw),
            patch.object(transport, "Timer") as timer,
        ):
            conn = transport._Connection(context, monotonic() + 5)
            conn.connect()
            self.assertEqual((conn.host, conn.port), ("openrouter.ai", 443))
            raw.connect.assert_called_once_with(address)
            context.wrap_socket.assert_called_once_with(
                raw, server_hostname="openrouter.ai"
            )
            seconds, interrupt = timer.call_args.args
            self.assertTrue(0 < seconds <= 5)
            interrupt(*timer.call_args.kwargs["args"])
            tls.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            conn.stop_timer()
            timer.return_value.cancel.assert_called_once()

    def test_expired_deadline_refuses_a_complete_response(self):
        _, conn = self.mock_connection(wire(b'{"id":"gen-demo"}'))
        with (
            patch.object(transport, "monotonic", side_effect=[0, 16]),
            self.assertRaisesRegex(transport.Refused, "^transport$"),
        ):
            self.client.chat({"model": MODEL})
        conn.request.assert_called_once()
        conn.stop_timer.assert_called_once()
        conn.close.assert_called_once()

    def test_total_deadline_caps_later_reads_and_refuses_late_paid_post(self):
        client = transport.OpenRouter("fixture-only")
        with patch.object(transport, "monotonic", return_value=100) as clock:
            with transport.request_deadline(32):
                factory, _ = self.mock_connection(wire())
                clock.return_value = 130
                self.assertEqual(client.key_info(), {})
                self.assertEqual(factory.call_args.args[1], 132)
                clock.return_value = 133
                with self.assertRaises(transport.Refused):
                    client.chat({"model": MODEL})
                self.assertEqual(factory.call_count, 1)
            with self.assertRaises(ValueError), transport.request_deadline(False):
                pass

    def test_post_timeout_and_verifying_context(self):
        factory, conn = self.mock_connection(wire(b"{}"))
        deadline_start = monotonic()
        self.client.chat({"model": MODEL})
        context, deadline = factory.call_args.args
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNone(context.keylog_filename)
        self.assertGreaterEqual(deadline, deadline_start + 15)
        self.assertLessEqual(deadline, monotonic() + 15)
        conn.stop_timer.assert_called_once()

    def test_probe_404_and_adapter_injection(self):
        with patch.object(sys, "path", [str(INFRA), *sys.path]):
            import token_plan_adapter as adapter
            import token_plan_probe as probe

            spec = importlib.util.spec_from_file_location(
                "_test_tp_probe_http", transport.__file__
            )
            compatible = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(compatible)

        self.assertIs(compatible.Refused, probe.Refused)
        with patch.object(compatible, "_Connection") as factory:
            conn = factory.return_value
            conn.getresponse.side_effect = [
                response(wire(status=b"404 Missing")),
                response(wire(b'{"data":{"id":"gen-demo"}}')),
            ]
            sleep = Mock()
            self.assertEqual(
                probe.wait_generation(
                    compatible.OpenRouter(PLACEHOLDER), "gen-demo", sleep
                ),
                {"id": "gen-demo"},
            )
            self.assertEqual([call.args for call in sleep.call_args_list], [(3,), (1,)])
        endpoint = {
            "tag": "wafer/us",
            "model_id": MODEL,
            "provider_name": "Wafer",
            "context_length": 65536,
            "max_completion_tokens": 4096,
            "status": 0,
            "supported_parameters": ["max_tokens", "reasoning"],
            "pricing": {
                "prompt": "0.00000005",
                "completion": "0.00000048",
                "input_cache_read": "0.000000018",
            },
        }
        _, conn = self.mock_connection(
            wire(json.dumps({"data": {"endpoints": [endpoint]}}).encode()),
            wire(status=b"429 Limited"),
        )
        prepared = adapter.prepare_request(
            {"model": MODEL, "messages": [{"role": "user", "content": "OK"}]}
        )
        result = adapter.execute(prepared, self.client, endpoint_id="ep_fixture")
        self.assertEqual(result.evidence["outcome"], "unknown_charge")
        self.assertEqual(result.evidence["chat_http_status"], 429)
        self.assertEqual(
            [call.args[0] for call in conn.request.call_args_list], ["GET", "POST"]
        )


if __name__ == "__main__":
    unittest.main()
