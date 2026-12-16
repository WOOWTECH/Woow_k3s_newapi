"""Offline serving command verification. All files, credentials and sockets are fixtures."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_service as service


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("offline")))
        self.enterContext(
            patch("socket.getaddrinfo", side_effect=AssertionError("offline"))
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = "sk-or-v1-" + "z" * 64
        self.channel = "test-private-channel-" + "x" * 30
        self.cfg = {
            "trusted_peer_ip": "10.42.1.18",
            "daily_nano": 10_000_000,
            "lifetime_nano": 30_000_000,
            "key_label": "sk-or-v1-zzz...zzzz",
            "endpoint_ids": {
                "deepseek/deepseek-v4.1-flash": "a",
                "z-ai/glm-5.3-flash": "b",
                "minimax/minimax-m3": "c",
            },
        }
        self.enterContext(patch.object(service, "CONFIG", self.root / "config.json"))
        self.enterContext(patch.object(service, "SUPPLIER", self.root / "supplier"))
        self.enterContext(patch.object(service, "CHANNEL", self.root / "channel"))
        self.factory = self.enterContext(patch.object(service, "make_server"))
        service.CONFIG.write_text(json.dumps(self.cfg))
        service.SUPPLIER.write_text(self.key)
        service.CHANNEL.write_text(self.channel)
        for item in (service.SUPPLIER, service.CHANNEL):
            item.chmod(0o400)

    def test_preflight_starts_no_dispatch_and_exposes_no_secret(self):
        with patch("builtins.print") as output:
            self.assertEqual(service.main(["--check"]), 0)
        server = self.factory.return_value.__enter__.return_value
        server.serve_forever.assert_not_called()
        self.factory.return_value.__exit__.assert_called_once()
        supplied = self.factory.call_args.kwargs
        self.assertEqual(supplied["endpoint_ids"], self.cfg["endpoint_ids"])
        self.assertEqual(supplied["listen_address"], ("127.0.0.1", 0))
        self.assertEqual(supplied["ledger_path"], service.LEDGER)
        self.assertEqual(supplied["evidence_mount"], service.EVIDENCE)
        self.assertNotIn(self.key, repr(output.call_args_list))
        self.assertNotIn(self.channel, repr(output.call_args_list))

    def test_serve_requires_explicit_mode_and_only_one_listener(self):
        for flags in [[], ["--serve", "--check"], ["--debug"], ["--serve", "--serve"]]:
            with patch("builtins.print"):
                self.assertEqual(service.main(flags), 2)
        self.factory.assert_not_called()
        self.assertEqual(service.main(["--serve"]), 0)
        self.assertEqual(
            self.factory.call_args.kwargs["listen_address"], ("0.0.0.0", 8080)
        )
        self.factory.return_value.__enter__.return_value.serve_forever.assert_called_once()
        self.factory.return_value.__exit__.assert_called_once()

    def test_ambiguous_configuration_never_reaches_supplier(self):
        for raw in [
            "{}",
            json.dumps(dict(self.cfg, debug=True)),
            json.dumps(dict(self.cfg, daily_nano=True)),
            json.dumps(dict(self.cfg, trusted_peer_ip="127.0.0.1")),
            json.dumps(dict(self.cfg, trusted_peer_ip="8.8.8.8")),
            json.dumps(dict(self.cfg, endpoint_ids={})),
            json.dumps(dict(self.cfg, lifetime_nano=1)),
            json.dumps(dict(self.cfg, key_label="sk-or-v1-abc...def")),
            json.dumps(self.cfg)[:-1] + ',"daily_nano":1000}',
            " " * 8200,
            '{"x":NaN}',
            "[]",
        ]:
            with self.subTest(raw=raw[:16]), patch("builtins.print"):
                service.CONFIG.write_text(raw)
                self.assertEqual(service.main(["--serve"]), 2)
                self.factory.assert_not_called()

    def test_missing_world_readable_or_multiline_credentials_are_denied(self):
        for value, mode in [
            (self.key, 0o644),
            (self.key + "\n", 0o400),
            ("", 0o400),
            ("x" * 257, 0o400),
        ]:
            service.SUPPLIER.chmod(0o600)
            service.SUPPLIER.write_text(value)
            service.SUPPLIER.chmod(mode)
            with patch("builtins.print"):
                self.assertEqual(service.main(["--serve"]), 2)
        service.CHANNEL.unlink()
        with patch("builtins.print"):
            self.assertEqual(service.main(["--check"]), 2)
        self.factory.assert_not_called()

    def test_redact_and_close_on_listener_failure(self):
        self.factory.return_value.__enter__.return_value.serve_forever.side_effect = (
            RuntimeError(self.key)
        )
        with patch("builtins.print") as output:
            self.assertEqual(service.main(["--serve"]), 2)
        self.assertNotIn(self.key, repr(output.call_args_list))
        self.factory.return_value.__exit__.assert_called_once()
