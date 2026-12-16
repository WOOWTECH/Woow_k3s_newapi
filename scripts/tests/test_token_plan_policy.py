import json
import sys
import unittest
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_plan_policy import (
    PolicyError,
    audit_generation,
    audit_reply,
    build_probe_request,
    check_key,
    output_limit,
)

MODELS = ("deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3-flash", "minimax/minimax-m3")
MODEL = MODELS[0]
SLUG = "fixture-provider/fp8/us"
CEILING = {"prompt": Decimal("0.12"), "completion": "1.5"}
KEY_NAME = "woow-token-plan-stg-1216"
_MISSING = object()


class VendorPolicyTest(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(
            Path(__file__)
            .with_name("token_plan_provider.json")
            .read_text(encoding="utf-8"),
            parse_float=Decimal,
        )
        self.key = self.fixture["key"]["data"]
        self.chat = self.fixture["chat"]
        self.generation = self.fixture["generation"]["data"]

    def assert_rejected(self, code, function, *args, **kwargs):
        with self.assertRaises(PolicyError) as caught:
            function(*args, **kwargs)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(caught.exception.args, (code,))

    def test_key_fresh_and_after_first_probe(self):
        self.assertEqual(check_key(self.key, trusted_binding=True), Decimal("0.03"))
        self.key.update(usage="0.000012", limit_remaining="0.029988")
        self.assertEqual(
            check_key(self.key, fresh=False, trusted_binding=True), Decimal("0.029988")
        )
        self.assert_rejected("key_fresh", check_key, self.key, trusted_binding=True)

    def test_name_takes_precedence_over_label_and_trusted_binding(self):
        self.assertEqual(check_key(dict(self.key, name=KEY_NAME)), Decimal("0.03"))
        named = dict(self.key, name=KEY_NAME)
        del named["label"]
        self.assertEqual(check_key(named), Decimal("0.03"))
        for name in ("other", KEY_NAME + " ", "", None, 0):
            self.assert_rejected(
                "key_name", check_key, dict(self.key, name=name), trusted_binding=True
            )

    def test_masked_label_requires_explicit_trusted_binding(self):
        self.assert_rejected("key_binding", check_key, self.key)
        self.assert_rejected("key_binding", check_key, self.key, trusted_binding=False)
        for flag in (1, "true", None, [], {}):
            self.assert_rejected(
                "key_binding", check_key, self.key, trusted_binding=flag
            )
        self.assert_rejected(
            "key_binding", check_key, dict(self.key, trusted_binding=True)
        )
        for label in (
            KEY_NAME,
            "sk-or-v1-" + "f" * 64,
            self.key["label"] + "\n",
            "sk-or-v1-...abc",
            "sk-or-v1-mk0....abc",
            None,
        ):
            self.assert_rejected(
                "key_label",
                check_key,
                dict(self.key, label=label),
                trusted_binding=True,
            )
        no_label = dict(self.key)
        del no_label["label"]
        self.assert_rejected("key_label", check_key, no_label, trusted_binding=True)
        four_char_suffix = dict(self.key, label="sk-or-v1-mk0...abcd")
        self.assertEqual(
            check_key(four_char_suffix, trusted_binding=True), Decimal("0.03")
        )

    def test_trusted_binding_still_requires_reset_role_and_zero_byok(self):
        cases = [
            ("limit_reset", "monthly", "key_reset"),
            ("limit_reset", _MISSING, "key_reset"),
            ("is_management_key", _MISSING, "key_type"),
            ("is_management_key", 0, "key_type"),
            ("is_management_key", True, "key_type"),
            ("is_provisioning_key", True, "key_type"),
            ("disabled", True, "key_type"),
            ("include_byok_in_limit", True, "key_byok"),
            ("include_byok_in_limit", _MISSING, "key_byok"),
            ("byok_usage", _MISSING, "key_byok"),
            ("byok_usage", "0.001", "key_byok"),
            ("byok_usage_weekly", "0.001", "key_byok"),
        ]
        for field, value, code in cases:
            with self.subTest(field=field):
                snapshot = dict(self.key)
                if value is _MISSING:
                    del snapshot[field]
                else:
                    snapshot[field] = value
                self.assert_rejected(
                    code, check_key, snapshot, fresh=False, trusted_binding=True
                )

    def test_trusted_binding_still_requires_finite_bounded_positive_balance(self):
        for value in (None, "", "NaN", "Infinity", False, -1, 0, "0.030001"):
            with self.subTest(value=value):
                self.assert_rejected(
                    "key_remaining",
                    check_key,
                    dict(self.key, limit_remaining=value),
                    trusted_binding=True,
                )
                self.assert_rejected(
                    "key_limit",
                    check_key,
                    dict(self.key, limit=value),
                    trusted_binding=True,
                )
        self.assert_rejected(
            "key_fresh",
            check_key,
            dict(self.key, usage_monthly="0.01"),
            trusted_binding=True,
        )
        self.assert_rejected(
            "key_fresh", check_key, self.key, fresh=1, trusted_binding=True
        )
        self.assert_rejected("key_binding", check_key, self.fixture["key"])
        self.assert_rejected(
            "key_shape",
            check_key,
            {**self.key, **self.fixture["error"]},
            trusted_binding=True,
        )

    def test_fixed_request_and_round_trip_for_each_allowed_model(self):
        for model in MODELS:
            with self.subTest(model=model):
                request = build_probe_request(model, SLUG, CEILING)
                self.assertEqual(
                    json.loads(json.dumps(request), parse_float=Decimal),
                    {
                        "model": model,
                        "messages": [{"role": "user", "content": "Reply OK."}],
                        "max_tokens": 8 if model == MODELS[0] else 256,
                        "stream": False,
                        "reasoning": (
                            {"enabled": False}
                            if model == MODELS[0]
                            else {"effort": "low", "exclude": True}
                        ),
                        "provider": {
                            "only": [SLUG],
                            "order": [SLUG],
                            "allow_fallbacks": False,
                            "require_parameters": True,
                            "max_price": {
                                "request": "0",
                                "prompt": "0.12",
                                "completion": "1.5",
                            },
                        },
                    },
                )
                receipt = audit_reply(model, dict(self.chat, model=model))
                self.assertIs(
                    audit_generation(
                        model, dict(self.generation, model=model), receipt
                    ),
                    True,
                )
                self.assertEqual(output_limit(model), 8 if model == MODELS[0] else 256)

    def test_body_refuses_aliases_slugs_with_wildcards_and_bad_ceiling(self):
        for model in ("openrouter/auto", MODEL + ":free", None, []):
            self.assert_rejected("model", build_probe_request, model, SLUG, CEILING)
        for slug in (
            "",
            "*",
            "Fake",
            "fixture,other",
            "/fixture",
            "fixture/",
            "fixture//fp8",
            "fixture/fp8\n",
            "fixture/../other",
            "fixture/fp8/us/fast/extra",
            [],
        ):
            self.assert_rejected(
                "provider_slug", build_probe_request, MODEL, slug, CEILING
            )
        for ceiling in ({}, {**CEILING, "request": "1"}, None):
            self.assert_rejected(
                "price_ceiling", build_probe_request, MODEL, SLUG, ceiling
            )
        for value in (
            1,
            0.1,
            True,
            "-1",
            "NaN",
            "Infinity",
            " 1",
            "1_0",
            "1e99999",
            "1e9999",
            "1e-9999",
            Decimal("sNaN"),
        ):
            self.assert_rejected(
                "price_ceiling",
                build_probe_request,
                MODEL,
                SLUG,
                dict(CEILING, prompt=value),
            )

    def test_ceiling_strings_preserve_decimal_value(self):
        for rate in (
            "0",
            "0.2999999999999999999",
            "9007199254740995",
            "1.234567890123456789",
        ):
            with self.subTest(rate=rate):
                request = json.loads(
                    json.dumps(
                        build_probe_request(MODEL, SLUG, dict(CEILING, prompt=rate))
                    ),
                    parse_float=Decimal,
                )
                actual = request["provider"]["max_price"]["prompt"]
                self.assertIs(type(actual), str)
                self.assertEqual(Decimal(actual), Decimal(rate))

    def test_reply_emits_exactly_sanitized_fields(self):
        self.chat["choices"][0]["message"]["content"] = "synthetic text to discard"
        self.chat["usage"]["cost_details"] = {"arbitrary": "synthetic detail"}
        self.assertEqual(
            audit_reply(MODEL, self.chat),
            {
                "prompt_tokens": 12,
                "completion_tokens": 2,
                "total_tokens": 14,
                "cache_read": 3,
                "cache_write": 1,
                "cost": "0.000012",
                "response_id_sha256": sha256(
                    self.chat["id"].encode("ascii")
                ).hexdigest(),
            },
        )

    def test_reply_refuses_errors_wrong_model_and_invalid_ids(self):
        self.assert_rejected("reply_model", audit_reply, MODEL, self.fixture["error"])
        self.assert_rejected(
            "reply_model", audit_reply, MODEL, dict(self.chat, model=MODELS[1])
        )
        self.assert_rejected(
            "reply_model", audit_reply, MODEL, {**self.chat, **self.fixture["error"]}
        )
        for value in ("gen-abc\n", "gen-測試", "gen-", "gen-" + "x" * 125, "", None):
            self.assert_rejected(
                "reply_id", audit_reply, MODEL, dict(self.chat, id=value)
            )

    def test_reply_requires_one_completed_text_choice(self):
        for choices in ([], self.chat["choices"] * 2, {}, [None]):
            self.assert_rejected(
                "reply_choices", audit_reply, MODEL, dict(self.chat, choices=choices)
            )
        choice = self.chat["choices"][0]
        for reason in ("length", "content_filter", "tool_calls", "error", None):
            self.assert_rejected(
                "reply_finish",
                audit_reply,
                MODEL,
                dict(self.chat, choices=[dict(choice, finish_reason=reason)]),
            )
        for message in (
            {},
            {"role": "assistant", "content": "\n"},
            {"role": "assistant", "content": "OK", "tool_calls": [{}]},
        ):
            self.assert_rejected(
                "reply_message",
                audit_reply,
                MODEL,
                dict(self.chat, choices=[dict(choice, message=message)]),
            )

    def test_reply_rejects_invalid_usage_and_preserves_cap_boundary(self):
        usage = self.chat["usage"]
        for changes in (
            {"completion_tokens": 9, "total_tokens": 21},
            {"completion_tokens": 0, "total_tokens": 12},
            {"prompt_tokens": True},
            {"prompt_tokens": 12.0},
            {"total_tokens": 15},
            {"completion_tokens_details": {"reasoning_tokens": 3}},
            {"prompt_tokens_details": {"cached_tokens": 12, "cache_write_tokens": 1}},
            {"prompt_tokens_details": {"cached_tokens": -1, "cache_write_tokens": 0}},
            {
                "prompt_tokens_details": {
                    "cached_tokens": False,
                    "cache_write_tokens": 0,
                }
            },
            {"prompt_tokens_details": {"cached_tokens": 3}},
        ):
            with self.subTest(changes=changes):
                self.assert_rejected(
                    "reply_usage",
                    audit_reply,
                    MODEL,
                    dict(self.chat, usage={**usage, **changes}),
                )
        self.assert_rejected(
            "reply_cache",
            audit_reply,
            MODEL,
            dict(self.chat, usage=dict(usage, prompt_tokens_details=None)),
        )
        self.assert_rejected(
            "reply_byok",
            audit_reply,
            MODEL,
            dict(self.chat, usage=dict(usage, is_byok=True)),
        )
        self.assert_rejected(
            "reply_byok",
            audit_reply,
            MODEL,
            dict(self.chat, openrouter_metadata={"is_byok": True}),
        )
        capped = dict(
            self.chat, usage=dict(usage, completion_tokens=8, total_tokens=20)
        )
        self.assertEqual(audit_reply(MODEL, capped)["completion_tokens"], 8)

    def test_reply_and_receipt_output_limits_are_per_model(self):
        for model in MODELS[1:]:
            with self.subTest(model=model):
                usage = dict(
                    self.chat["usage"], completion_tokens=256, total_tokens=268
                )
                raw = dict(self.chat, model=model, usage=usage)
                self.assertEqual(audit_reply(model, raw)["completion_tokens"], 256)
                too_large = dict(
                    raw, usage=dict(usage, completion_tokens=257, total_tokens=269)
                )
                self.assert_rejected("reply_usage", audit_reply, model, too_large)

                receipt = audit_reply(model, dict(self.chat, model=model))
                large_receipt = audit_reply(model, raw)
                large_generation = dict(
                    self.generation,
                    model=model,
                    tokens_completion=256,
                    native_tokens_completion=256,
                )
                self.assertIs(
                    audit_generation(model, large_generation, large_receipt), True
                )
                receipt["completion_tokens"] = 257
                receipt["total_tokens"] = receipt["prompt_tokens"] + 257
                self.assert_rejected(
                    "receipt_usage",
                    audit_generation,
                    model,
                    dict(self.generation, model=model),
                    receipt,
                )

    def test_reply_rejects_invalid_costs(self):
        for cost in (
            True,
            None,
            "-0.1",
            "0.030001",
            "1e-129",
            "NaN",
            float("nan"),
            "vendor detail",
        ):
            self.assert_rejected(
                "reply_cost",
                audit_reply,
                MODEL,
                dict(self.chat, usage=dict(self.chat["usage"], cost=cost)),
            )
        self.chat["usage"]["cost"] = 0
        self.assertEqual(audit_reply(MODEL, self.chat)["cost"], "0")

    def test_generation_rejects_mismatch_and_nonfinal_records(self):
        receipt = audit_reply(MODEL, self.chat)
        cases = [
            ("id", "gen-offline-fixture-002", "generation_id"),
            ("model", MODELS[1], "generation_model"),
            ("cancelled", True, "generation_finish"),
            ("finish_reason", "length", "generation_finish"),
            ("streamed", True, "generation_finish"),
            ("is_byok", None, "generation_byok"),
            ("is_byok", True, "generation_byok"),
            ("provider_responses", [{}, {}], "generation_attempts"),
            ("tokens_prompt", False, "generation_usage"),
            ("tokens_prompt", "12", "generation_usage"),
            ("tokens_completion", 9, "generation_usage"),
            ("native_tokens_completion", 9, "generation_usage"),
            ("native_tokens_prompt", False, "generation_usage"),
            ("native_tokens_completion", "2", "generation_usage"),
            ("native_tokens_cached", 1, "generation_cache"),
            ("native_tokens_cached", None, "generation_cache"),
            ("total_cost", "0.000013", "generation_cost"),
            ("total_cost", None, "generation_cost"),
        ]
        for field, value, code in cases:
            with self.subTest(field=field, value=value):
                data = dict(self.generation, **{field: value})
                self.assert_rejected(code, audit_generation, MODEL, data, receipt)
        self.assertIs(
            audit_generation(
                MODEL,
                dict(self.generation, tokens_prompt=13, tokens_completion=3),
                receipt,
            ),
            True,
        )
        self.assert_rejected(
            "generation_usage",
            audit_generation,
            MODEL,
            dict(self.generation, native_tokens_prompt=13),
            receipt,
        )
        self.assert_rejected(
            "generation_model", audit_generation, MODEL, self.fixture["error"], receipt
        )

    def test_generation_uses_normalized_finish_reason(self):
        receipt = audit_reply(MODEL, self.chat)
        for native in (None, "end_turn", "STOP"):
            self.assertIs(
                audit_generation(
                    MODEL, dict(self.generation, native_finish_reason=native), receipt
                ),
                True,
            )
        for reason in (None, "length", "content_filter", "tool_calls", "error"):
            data = dict(
                self.generation, finish_reason=reason, native_finish_reason="stop"
            )
            self.assert_rejected(
                "generation_finish", audit_generation, MODEL, data, receipt
            )
        del self.generation["finish_reason"]
        self.assert_rejected(
            "generation_finish", audit_generation, MODEL, self.generation, receipt
        )

    def test_generation_cache_reads_use_documented_nullable_field(self):
        self.chat["usage"]["prompt_tokens_details"]["cached_tokens"] = 0
        receipt = audit_reply(MODEL, self.chat)
        for count in (0, None):
            data = dict(self.generation, native_tokens_cached=count)
            self.assertIs(audit_generation(MODEL, data, receipt), True)
        for count in (3, False, "0", -1):
            data = dict(self.generation, native_tokens_cached=count)
            self.assert_rejected(
                "generation_cache", audit_generation, MODEL, data, receipt
            )
        del self.generation["native_tokens_cached"]
        self.generation["cache_read"] = 0
        self.assert_rejected(
            "generation_cache", audit_generation, MODEL, self.generation, receipt
        )

    def test_generation_validates_receipt_shape_and_types(self):
        receipt = audit_reply(MODEL, self.chat)
        for field, value, code in [
            ("extra", "synthetic detail", "receipt_shape"),
            ("cache_write", True, "receipt_usage"),
            ("total_tokens", 13, "receipt_usage"),
            ("cost", Decimal("0.000012"), "receipt_cost"),
            ("response_id_sha256", self.chat["id"], "receipt_id"),
        ]:
            with self.subTest(field=field):
                self.assert_rejected(
                    code,
                    audit_generation,
                    MODEL,
                    self.generation,
                    dict(receipt, **{field: value}),
                )
        self.generation["total_cost"] = "0.0000120"
        self.assertIs(audit_generation(MODEL, self.generation, receipt), True)

    def test_canonical_generation_model_requires_matching_single_attempt(self):
        receipt = audit_reply(MODEL, self.chat)
        canonical = {
            "status": 200,
            "is_byok": False,
            "endpoint_id": "fixture-endpoint",
            "routed_service_tier": None,
            "model_permaslug": "deepseek/deepseek-v4.1-flash-20260910",
            "provider_name": self.generation["provider_name"],
            "error": None,
        }
        data = dict(
            self.generation,
            model="deepseek/deepseek-v4.1-flash-20260910",
            provider_responses=[canonical],
        )
        self.assertIs(audit_generation(MODEL, data, receipt), True)
        self.assert_rejected(
            "generation_attempts",
            audit_generation,
            MODEL,
            dict(data, provider_responses=None),
            receipt,
        )
        for attempt in (
            dict(canonical, model_permaslug="wrong/model"),
            dict(canonical, status=500),
            dict(canonical, is_byok=True),
        ):
            self.assert_rejected(
                "generation_attempts",
                audit_generation,
                MODEL,
                dict(data, provider_responses=[attempt]),
                receipt,
            )
        self.assert_rejected(
            "generation_attempts",
            audit_generation,
            MODEL,
            dict(data, provider_responses=[canonical, canonical]),
            receipt,
        )
        # A canonical slug is allowed only for generation; chat remains strict.
        self.assert_rejected(
            "reply_model",
            audit_reply,
            MODEL,
            dict(self.chat, model="deepseek/deepseek-v4.1-flash-20260910"),
        )


if __name__ == "__main__":
    unittest.main()
