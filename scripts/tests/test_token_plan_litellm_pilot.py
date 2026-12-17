"""All fixtures are synthetic. No LiteLLM, database or customer access."""

import hashlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_litellm_pilot as pilot

HOST = "pilot.invalid"
ALIAS = "woow-token-plan-stg-0000"
KEY = "sk-" + "fixture" * 3
MODEL = "deepseek/deepseek-v4.1-flash"
REF = "a" * 64
FAIL = pilot.AdapterError


def sha(x):
    return hashlib.sha256(x.encode()).hexdigest()


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(pilot, "_HOST_DIGEST", sha(HOST)))
        self.client = pilot.StagingPilot(HOST, KEY, ALIAS)
        self.enterContext(
            patch("socket.getaddrinfo", side_effect=AssertionError("network"))
        )
        self.call = self.enterContext(patch.object(self.client, "_call"))
        self.info = {
            "key": sha(KEY),
            "info": {
                "models": list(pilot._PINS),
                "key_alias": ALIAS,
                "max_budget": D("0.03"),
                "expires": (
                    datetime.now(timezone.utc) + timedelta(hours=2)
                ).isoformat(),
                "tpm_limit": 16384,
                "rpm_limit": 6,
                "spend": D("0.00000179"),
            },
        }
        self.call.return_value = (self.info, None)

    def test_reject_wrong_host_nonpilot_or_provider_credential(self):
        for host, key, alias in [
            (HOST + "x", KEY, ALIAS),
            (HOST, "sk-or-" + KEY, ALIAS),
            (HOST, KEY, ALIAS.replace("stg", "prod")),
        ]:
            with self.assertRaises(FAIL):
                pilot.StagingPilot(host, key, alias)
        self.assertNotIn(KEY, repr(self.client))

    def test_budget_and_scope(self):
        self.assertEqual(self.client.balance_used_nano(), 1790)
        original = self.info["info"].copy()
        for key, value in (
            ("models", []),
            ("models", [*pilot._PINS, "extra"]),
            ("blocked", True),
            ("budget_duration", "1d"),
            ("key_alias", "wrong"),
            ("max_budget", 1),
            ("expires", "1970-01-01T00:00:00Z"),
            ("aliases", {"old": "new"}),
            ("router_settings", {"num_retries": 1}),
            ("spend", D("NaN")),
            ("spend", D("1e-10")),
        ):
            self.info["info"] = {**original, key: value}
            with self.subTest(key=key), self.assertRaises(FAIL):
                self.client.balance_used_nano()
        self.info["info"] = original
        self.info["key"] = "b" * 64
        with self.assertRaises(FAIL):
            self.client.balance_used_nano()

    def test_no_dispatch_when_no_budget_or_claim(self):
        with self.assertRaisesRegex(FAIL, "pilot_claim"):
            self.client.probe(MODEL, claim=lambda *_: False)
        self.info["info"]["spend"] = D("0.03")
        with self.assertRaisesRegex(FAIL, "pilot_budget"):
            self.client.probe(MODEL, claim=lambda *_: True)
        self.assertEqual([item.args for item in self.call.call_args_list], [(), ()])

    def test_lost_reply_and_duplicate_claim(self):
        claims = set()

        def once(model, *_):
            if model in claims:
                return False
            claims.add(model)
            return True

        self.call.side_effect = [(self.info, None), TimeoutError(), (self.info, None)]
        with self.assertRaises(TimeoutError):
            self.client.probe(MODEL, claim=once)
        with self.assertRaisesRegex(FAIL, "pilot_claim"):
            self.client.probe(MODEL, claim=once)
        self.assertEqual(sum(bool(c.args) for c in self.call.call_args_list), 1)

    def test_cost_and_reply_checks(self):
        answer = {
            "id": "gen-synthetic",
            "object": "chat.completion",
            "model": MODEL,
            "provider": "Wafer",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "YES"},
                }
            ],
            "usage": {
                "prompt_tokens": 7,
                "completion_tokens": 3,
                "total_tokens": 10,
                "is_byok": False,
                "cost": D("0.00000179"),
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        }
        for cost in (1790, 1791):
            self.call.side_effect = [(self.info, None), (answer, cost)]
            if cost == 1790:
                r = self.client.probe(MODEL, claim=lambda *_: True)
                self.assertEqual(r["cost_nano"], 1790)
                self.assertNotIn("gen-synthetic", repr(r))
                self.assertNotIn("YES", repr(r))
            else:
                with self.assertRaisesRegex(FAIL, "pilot_price"):
                    self.client.probe(MODEL, claim=lambda *_: True)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.x = {
            "model": MODEL,
            "id_digest": REF,
            "inp": 7,
            "out": 3,
            "cache": 0,
            "cost_nano": 1790,
        }
        self.r = {
            "model": MODEL,
            "rid": REF,
            "inp": 7,
            "out": 3,
            "total": 10,
            "spend": D("0.00000179"),
            "openrouter": True,
            "group_match": True,
            "cache_hit": False,
        }

    def compare(self, x, r, n=1790):
        return pilot.compare_batch(x, r, before_nano=3, after_nano=3 + n)

    def test_success_never_settles_a_member(self):
        result = self.compare([self.x], [self.r])
        self.assertIs(result["independent_supplier_posting"], False)
        self.assertEqual(result["internal_nano"], 1790)

    def test_mcp_projection_requires_the_expected_key_and_discards_private_fields(self):
        event = {
            "api_key": REF,
            "request_id": "gen-fixture",
            "model": "openrouter/" + MODEL,
            "model_group": MODEL,
            "custom_llm_provider": "openrouter",
            "cache_hit": "False",
            "spend": D("0.00000179"),
            "prompt_tokens": 7,
            "completion_tokens": 3,
            "total_tokens": 10,
            "metadata": {"sensitive": "hidden"},
        }
        rows = pilot.spend_rows([event], expected_key_digest=REF)
        for private in ("gen-fixture", REF, "hidden"):
            self.assertNotIn(private, repr(rows))
        x = {**self.x, "id_digest": sha("gen-fixture")}
        self.assertEqual(self.compare([x], rows)["internal_nano"], 1790)
        rows = pilot.spend_rows(
            [{**event, "cache_hit": "None"}], expected_key_digest=REF
        )
        result = self.compare([x], rows)
        self.assertEqual(result["unknown_proxy_cache"], 1)
        self.assertEqual(result["unknown_stream_flag"], 1)
        for name, value in (
            ("api_key", "b" * 64),
            ("model_group", "other"),
            ("cache_hit", None),
            ("cache_hit", "True"),
            ("request_id", ""),
            ("stream", True),
            ("custom_llm_provider", "other"),
        ):
            with self.subTest(name=name), self.assertRaises(FAIL):
                pilot.spend_rows([{**event, name: value}], expected_key_digest=REF)

    def test_cached_tokens_price(self):
        m = "minimax/minimax-m3"
        x = {**self.x, "model": m, "inp": 201, "cache": 192, "cost_nano": 17820}
        r = {**self.r, "model": m, "inp": 201, "total": 204, "spend": D("0.00001782")}
        self.assertEqual(self.compare([x], [r], 17820)["internal_nano"], 17820)
        with self.assertRaises(FAIL):
            self.compare([{**x, "cache": 0}], [r], 17820)

    def test_disputed_or_missing_rows(self):
        for field, value in (
            ("model", "other"),
            ("rid", "b" * 64),
            ("cache_hit", True),
            ("stream", True),
            ("group_match", False),
            ("openrouter", False),
            ("inp", True),
            ("out", 2),
            ("total", 9),
            ("spend", D("0.000001791")),
            ("spend", 0.00000179),
        ):
            with self.subTest(field=field), self.assertRaises(FAIL):
                self.compare([self.x], [{**self.r, field: value}])
        for x, r, n in (
            ([self.x], [], 1790),
            ([self.x], [self.r], 1791),
            ([self.x] * 2, [self.r] * 2, 3580),
            ([self.x, {**self.x, "id_digest": "b" * 64}], [self.r] * 2, 3580),
        ):
            with self.assertRaises(FAIL):
                self.compare(x, r, n)
