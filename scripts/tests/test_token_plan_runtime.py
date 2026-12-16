"""Offline tests for production composition. All inputs and wire replies are fixtures."""

import io
import json
import socket
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from http.server import HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_runtime as runtime
from token_plan_admission import Admission
from token_plan_gateway import PATH, REQUEST_ID_HEADER
from token_plan_meter import KeyScope, PostedDebit

KEY = "sk-or-v1-TST-fixture-for-offline-unit-tests-FAKE"
LABEL = "sk-or-v1-TST...FAKE"
TOKEN = "private-channel-fixture-token"
PEER = ("192.0.2.10", 40000)
MODEL = "deepseek/deepseek-v4.1-flash"
CANONICAL = MODEL + "-20260910"
ENDPOINTS = {
    MODEL: "wafer-endpoint",
    "z-ai/glm-5.3-flash": "zai-endpoint",
    "minimax/minimax-m3": "minimax-endpoint",
}
DAILY = 25_000_000
LIMIT = 50_000_000
COST = 1460
REF = "gen-offline-production-wiring"
WINDOW = "a" * 64


def snapshot(used=0, **overrides):
    return {
        "label": LABEL,
        "is_management_key": False,
        "limit_reset": None,
        "include_byok_in_limit": False,
        "byok_usage": 0,
        "byok_usage_daily": 0,
        "byok_usage_weekly": 0,
        "byok_usage_monthly": 0,
        "limit": Decimal(LIMIT).scaleb(-9),
        "usage": Decimal(used).scaleb(-9),
        "limit_remaining": Decimal(LIMIT - used).scaleb(-9),
        **overrides,
    }


class MemorySocket:
    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = bytearray()

    def settimeout(self, _timeout):
        pass

    def makefile(self, _mode, *_args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)


class GatewayRuntimeTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "persistent #55 ledger.sqlite3"
        self.ledger = Admission(self.path)
        self.binding = runtime.credential_binding(KEY)
        self.digest = self.ledger.register(
            self.binding, daily_nano=DAILY, lifetime_nano=LIMIT
        )
        self.authority = Mock(spec=["scope", "debit"])
        self.authority.scope.return_value = KeyScope(
            self.digest, WINDOW, LIMIT, dedicated=True, exclusive=True, no_byok=True
        )
        self.key_info = self.enterContext(patch.object(runtime.OpenRouter, "key_info"))
        self.key_info.return_value = snapshot()
        self.transport = self.enterContext(
            patch.object(
                runtime.OpenRouter,
                "_request",
                side_effect=AssertionError("unexpected supplier I/O"),
            )
        )
        self.sock = self.enterContext(patch("socket.socket")).return_value
        self.sock.getsockname.return_value = ("127.0.0.1", 8080)
        for function in ("getaddrinfo", "gethostbyaddr", "getfqdn"):
            self.enterContext(
                patch.object(socket, function, side_effect=AssertionError("offline"))
            )

    def make(self, **overrides):
        server = runtime.make_server(
            **{
                "listen_address": ("127.0.0.1", 8080),
                "trusted_peer_ip": PEER[0],
                "channel_token": TOKEN,
                "endpoint_ids": ENDPOINTS,
                "openrouter_key": KEY,
                "key_label": LABEL,
                "authority": self.authority,
                "ledger_path": self.path,
                "daily_nano": DAILY,
                "lifetime_nano": LIMIT,
                **overrides,
            }
        )
        return self.enterContext(server)

    def exchange(self, server, logical_id, *, auth=TOKEN, peer=PEER):
        payload = json.dumps(
            {
                "model": MODEL,
                "stream": False,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "Offline request"}],
            }
        ).encode()
        wire = (
            f"POST {PATH} HTTP/1.1\r\nHost: private.invalid\r\n"
            f"Authorization: Bearer {auth}\r\n"
            f"{REQUEST_ID_HEADER}: {logical_id}\r\n"
            f"X-Forwarded-For: {PEER[0]}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
        ).encode()
        sock = MemorySocket(wire + payload)
        server.RequestHandlerClass(sock, peer, server)
        headers, body = bytes(sock.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(body)

    def deny_start(self, code, **overrides):
        with self.assertRaisesRegex(runtime.GatewayRuntimeError, f"^{code}$") as error:
            self.make(**overrides)
        self.assertTrue(error.exception.__suppress_context__)
        self.sock.bind.assert_not_called()
        self.transport.assert_not_called()

    def execute_sql(self, statement, args):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(statement, args)

    def test_credential_binding_is_deterministic_and_separate_from_raw_key_hash(self):
        self.assertEqual(runtime.credential_binding(KEY), self.binding)
        self.assertNotEqual(runtime.credential_binding(KEY + "X"), self.binding)
        self.assertNotEqual(sha256(KEY.encode()).hexdigest(), self.binding)
        self.assertEqual(
            self.digest, sha256(b"credential\x00" + self.binding.encode()).hexdigest()
        )

    def test_authority_mount_required_before_network_and_bind(self):
        with patch.object(runtime, "IndependentDebits") as authority:
            authority.return_value.scope.side_effect = ValueError("unverified mount")
            self.deny_start(
                "key_preflight_failed", authority=None, evidence_mount="/receipts"
            )
            authority.assert_called_once_with("/receipts", binding_sha256=self.digest)
            self.key_info.assert_not_called()
        self.deny_start("invalid_configuration", evidence_mount="/receipts")
        self.deny_start("invalid_configuration", daily_nano=LIMIT + 1)
        self.deny_start("invalid_configuration", trusted_peer_ip="0.0.0.0")
        self.deny_start("invalid_configuration", trusted_peer_ip="224.0.0.1")
        self.deny_start("invalid_configuration", trusted_peer_ip="203.0.113.1%eth0")

    def test_fresh_independent_reader_per_meter(self):
        with (
            patch.object(
                runtime, "IndependentDebits", return_value=self.authority
            ) as factory,
            self.make(authority=None, evidence_mount="/receipts") as server,
        ):
            self.authority.scope.return_value = None
            self.assertEqual(self.exchange(server, "9" * 32)[0], 400)
            self.assertEqual(factory.call_count, 2)
            self.transport.assert_not_called()

    def test_preflight_is_read_only_and_returns_a_serial_server(self):
        server = self.make()
        self.assertIsInstance(server, HTTPServer)
        self.assertNotIsInstance(server, ThreadingMixIn)
        self.sock.bind.assert_called_once_with(("127.0.0.1", 8080))
        self.key_info.assert_called_once_with()
        self.assertEqual(self.authority.scope.call_count, 2)
        self.authority.scope.assert_called_with(self.digest)
        self.authority.debit.assert_not_called()
        self.transport.assert_not_called()

    def test_missing_empty_and_unregistered_ledger_are_never_initialized(self):
        missing = self.path.with_name("missing.sqlite3")
        blank = self.path.with_name("blank.sqlite3")
        blank.touch()
        other = self.path.with_name("unregistered.sqlite3")
        Admission(other)
        for path in (missing, blank, other):
            with self.subTest(path=path):
                self.deny_start("ledger_preflight_failed", ledger_path=path)
        self.assertFalse(missing.exists())
        self.assertEqual(blank.stat().st_size, 0)
        with self.assertRaisesRegex(ValueError, "^binding_unregistered$"):
            Admission(other).budget(self.binding)
        self.key_info.assert_not_called()
        self.authority.scope.assert_not_called()

    def test_wrong_caps_or_credential_refuse_before_supplier_reads(self):
        for overrides in (
            {"daily_nano": DAILY + 1},
            {"lifetime_nano": LIMIT + 1},
            {"openrouter_key": KEY.replace("offline", "different")},
        ):
            with self.subTest(overrides=overrides):
                self.deny_start("ledger_preflight_failed", **overrides)
        self.key_info.assert_not_called()

    def test_all_unresolved_ledger_states_refuse_startup(self):
        for state in ("in_flight", "unknown", "review_held"):
            with self.subTest(state=state):
                self.execute_sql(
                    "INSERT INTO requests(digest, binding, day, held_nano, state) "
                    "VALUES ('test', ?, 0, ?, ?)",
                    (self.digest, COST, state),
                )
                self.deny_start("ledger_preflight_failed")
                self.execute_sql("DELETE FROM requests WHERE digest = ?", ("test",))
        self.key_info.assert_not_called()

    def test_inconsistent_ledger_history_refuses_even_if_key_matches(self):
        self.execute_sql(
            "UPDATE bindings SET confirmed_nano = ? WHERE digest = ?",
            (COST, self.digest),
        )
        self.key_info.return_value = snapshot(COST)
        self.deny_start("ledger_preflight_failed")
        self.key_info.assert_not_called()

    def test_unverified_key_counters_and_history_refuse_startup(self):
        for key_info in (
            snapshot(COST),  # Internally valid, but missing from the ledger.
            snapshot(byok_usage_daily=1),
            snapshot(include_byok_in_limit=True),
            snapshot(limit_reset="monthly"),
            snapshot(limit_remaining=0),
            snapshot(limit=1, limit_remaining=1),
            snapshot(label="sk-or-v1-ABC...FAKE"),
        ):
            with self.subTest(key_info=key_info):
                self.key_info.return_value = key_info
                self.deny_start("key_preflight_failed")

    def test_authority_required_and_exceptions_redacted(self):
        self.deny_start("invalid_configuration", authority=object())
        self.authority.scope.side_effect = RuntimeError("protected authority error")
        self.deny_start("key_preflight_failed")
        self.key_info.assert_not_called()
        self.authority.scope.side_effect = None
        self.key_info.side_effect = RuntimeError("protected transport error")
        self.deny_start("key_preflight_failed")

    def test_invalid_channel_and_endpoint_config_denied_before_read(self):
        self.deny_start("invalid_configuration", channel_token=KEY)
        self.deny_start("invalid_configuration", channel_token="short")
        self.deny_start("invalid_configuration", endpoint_ids={MODEL: "only-one"})
        self.key_info.assert_not_called()

    def test_peer_and_channel_checks_prevent_dispatch(self):
        server = self.make()
        self.assertEqual(
            self.exchange(server, "1" * 32, peer=("192.0.2.20", 80))[0], 403
        )
        self.assertEqual(self.exchange(server, "2" * 32, auth=KEY)[0], 401)
        self.transport.assert_not_called()
        self.key_info.assert_called_once_with()

    def install_completion_fixture(self):
        cost_usd = Decimal(COST).scaleb(-9)
        provider_fields = {
            "tag": "wafer/us",
            "provider_name": "Wafer",
            "model_id": MODEL,
            "endpoint_id": ENDPOINTS[MODEL],
            "status": 0,
            "context_length": 65_536,
            "max_completion_tokens": 4096,
            "supported_parameters": ["max_tokens", "reasoning"],
            "pricing": {
                "prompt": "0.00000005",
                "completion": "0.00000048",
                "input_cache_read": "0.000000018",
            },
        }
        chat = {
            "id": REF,
            "object": "chat.completion",
            "model": MODEL,
            "provider": "Wafer",
            "created": 1_700_000_000,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "offline response"},
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 0},
                "cost": cost_usd,
                "is_byok": False,
            },
        }
        generation = {
            "id": REF,
            "model": CANONICAL,
            "provider_name": "Wafer",
            "finish_reason": "stop",
            "cancelled": False,
            "streamed": False,
            "is_byok": False,
            "provider_responses": [
                {
                    "status": 200,
                    "provider_name": "Wafer",
                    "endpoint_id": ENDPOINTS[MODEL],
                    "model_permaslug": CANONICAL,
                    "is_byok": False,
                }
            ],
            "native_tokens_prompt": 10,
            "native_tokens_completion": 2,
            "native_tokens_cached": 0,
            "total_cost": cost_usd,
        }
        expected = {
            ("GET", f"/models/{MODEL}/endpoints"): {
                "data": {"endpoints": [provider_fields]}
            },
            ("POST", "/chat/completions"): chat,
            ("GET", f"/generation?id={REF}"): {"data": generation},
        }
        self.transport.side_effect = lambda method, path, *args: expected[method, path]

    def test_receipt_requires_real_meter_and_restart_accepts_reconciled_history(self):
        self.install_completion_fixture()
        self.key_info.side_effect = [
            snapshot(),
            snapshot(),
            snapshot(COST),
            snapshot(COST),
        ]
        generation = sha256(REF.encode()).hexdigest()
        self.authority.debit.return_value = PostedDebit(
            self.digest, WINDOW, generation, "b" * 64, COST, is_byok=False
        )
        server = self.make()
        status, body = self.exchange(server, "1" * 32)
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], REF)
        self.assertNotIn("cost", body["usage"])
        row = self.ledger.lookup("1" * 32)
        self.assertEqual((row["state"], row["charged_nano"]), ("settled", COST))
        self.authority.debit.assert_called_once_with(self.digest, WINDOW, generation)
        self.assertEqual(self.exchange(server, "1" * 32)[0], 400)
        self.assertEqual(
            [call.args[:2] for call in self.transport.call_args_list],
            [
                ("GET", f"/models/{MODEL}/endpoints"),
                ("POST", "/chat/completions"),
                ("GET", f"/generation?id={REF}"),
            ],
        )
        server.server_close()
        self.make()

    def test_scope_loss_before_dispatch_blocks_supplier_post(self):
        server = self.make()
        self.authority.scope.return_value = None
        self.assertEqual(self.exchange(server, "1" * 32)[0], 400)
        self.transport.assert_not_called()
        self.assertIsNone(self.ledger.lookup("1" * 32))

    def test_missing_posted_debit_fences_later_requests(self):
        self.install_completion_fixture()
        self.authority.debit.return_value = None
        self.key_info.side_effect = [snapshot(), snapshot()] + [snapshot(COST)] * 4
        meter_class = runtime.OpenRouterMeter

        def no_wait_meter(*args, **kwargs):
            return meter_class(*args, **kwargs, sleep=lambda _: None)

        with patch.object(runtime, "OpenRouterMeter", side_effect=no_wait_meter):
            server = self.make()
            status, body = self.exchange(server, "1" * 32)
            self.assertEqual((status, body["error"]["code"]), (400, "delivery_blocked"))
            self.assertEqual(self.ledger.lookup("1" * 32)["state"], "unknown")
            self.assertEqual(self.exchange(server, "2" * 32)[0], 400)
        self.assertEqual(self.transport.call_count, 3)
        self.assertEqual(self.authority.debit.call_count, 4)
        self.assertIsNone(self.ledger.lookup("2" * 32))

    def test_failed_paid_post_is_attempted_once_and_redacted(self):
        self.install_completion_fixture()
        reply = self.transport.side_effect

        def fail_post(method, path, *args):
            if method == "POST":
                raise RuntimeError("protected wire error")
            return reply(method, path, *args)

        self.transport.side_effect = fail_post
        server = self.make()
        status, body = self.exchange(server, "1" * 32)
        self.assertEqual((status, body["error"]["code"]), (400, "delivery_blocked"))
        self.assertNotIn("protected", json.dumps(body))
        self.assertEqual(self.ledger.lookup("1" * 32)["state"], "unknown")
        self.authority.debit.assert_not_called()
        self.assertEqual(self.exchange(server, "2" * 32)[0], 400)
        self.assertEqual(
            [call.args[:2] for call in self.transport.call_args_list],
            [
                ("GET", f"/models/{MODEL}/endpoints"),
                ("POST", "/chat/completions"),
            ],
        )

    def test_removed_ledger_is_never_recreated_on_request(self):
        server = self.make()
        self.path.unlink()
        self.assertEqual(self.exchange(server, "1" * 32)[0], 400)
        self.assertFalse(self.path.exists())
        self.transport.assert_not_called()
        self.key_info.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
