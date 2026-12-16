"""Offline contract tests for the strict rc.44 upstream adapter."""

import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_plan_adapter import MAX_CONTEXT, AdapterError, execute, prepare_request

MODEL = "deepseek/deepseek-v4.1-flash"
CANONICAL = MODEL + "-20260910"
REF = "gen-private-offline-id"
ENDPOINT = "ep-offline-wafer-us"
COST = Decimal("0.000001396")  # 8 uncached, 2 cache hits, 2 output.
QUESTION = "請用兩句話解釋天空為何是藍色。"
ANSWER = "  天空呈藍色是因為大氣散射陽光。\n較短的藍光波長更容易被散射。\n"


class StatusError(Exception):
    def __init__(self, status):
        super().__init__("private upstream error body")
        self.status = status


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.body = {
            "model": MODEL,
            "max_tokens": 4096,
            "stream": False,
            "messages": [
                {"role": "system", "content": "Reply in Traditional Chinese."},
                {"role": "user", "content": QUESTION},
            ],
        }
        self.endpoint = {
            "tag": "wafer/us",
            "provider_name": "Wafer",
            "model_id": MODEL,
            "endpoint_id": ENDPOINT,
            "status": 0,
            "context_length": MAX_CONTEXT,
            "max_completion_tokens": 4096,
            "supported_parameters": ["max_tokens", "reasoning"],
            "pricing": {
                "prompt": "0.00000005",
                "completion": "0.00000048",
                "input_cache_read": "0.000000018",
            },
        }
        self.chat = {
            "id": REF,
            "object": "chat.completion",
            "model": CANONICAL,
            "created": 1797420000,
            "provider": "Wafer",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": ANSWER,
                        "reasoning": "private analysis",
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 2, "audio_tokens": None},
                "completion_tokens_details": {
                    "reasoning_tokens": 1,
                    "audio_tokens": None,
                },
                "cost": COST,
                "is_byok": False,
                "server_tool_use_details": {"web_search_requests": 0},
            },
        }
        self.attempt = {
            "status": 200,
            "provider_name": "Wafer",
            "model_permaslug": CANONICAL,
            "endpoint_id": ENDPOINT,
            "is_byok": False,
        }
        self.generation = {
            "id": REF,
            "model": CANONICAL,
            "provider_name": "Wafer",
            "streamed": False,
            "cancelled": False,
            "finish_reason": "stop",
            "is_byok": False,
            "native_tokens_prompt": 10,
            "native_tokens_completion": 2,
            "native_tokens_cached": 2,
            "native_tokens_reasoning": 1,
            "tokens_prompt": 3,
            "tokens_completion": 1,
            "total_cost": COST,
            "provider_responses": [self.attempt],
        }
        self.client = Mock(spec=["endpoint_data", "chat", "generation"])
        self.client.endpoint_data.return_value = {"endpoints": [self.endpoint]}
        self.client.chat.return_value = self.chat
        self.client.generation.return_value = self.generation
        self.sleep = Mock()

    def run_adapter(self, **kwargs):
        return execute(
            prepare_request(self.body),
            self.client,
            endpoint_id=ENDPOINT,
            sleep=self.sleep,
            **kwargs,
        )

    def test_arbitrary_member_text_and_sanitized_reply(self):
        prepared = prepare_request(json.dumps(self.body).encode())
        self.assertEqual(prepared.max_cost_usd, Decimal("0.00503808"))
        self.body["messages"][1]["content"] = "mutated"
        result = execute(prepared, self.client, endpoint_id=ENDPOINT, sleep=self.sleep)
        self.assertEqual(result.evidence["outcome"], "verified")
        self.assertEqual(result.evidence["charge_state"], "verified_generation")
        self.assertTrue(result.evidence["provider_attempt_verified"])
        self.assertTrue(result.evidence["no_byok"])
        self.assertEqual(result.evidence["normalized_prompt_tokens"], 3)
        self.assertEqual(result.evidence["native_prompt_tokens"], 10)
        self.assertEqual(result.evidence["native_cached_tokens"], 2)
        self.assertFalse(result.evidence["stream_requested"])
        self.assertFalse(result.evidence["provider_streamed"])
        self.assertEqual(result.evidence["expected_cost_usd"], str(COST))
        self.assertEqual(result.reply["model"], MODEL)
        self.assertEqual(
            result.reply["choices"][0]["message"],
            {"role": "assistant", "content": ANSWER},
        )
        self.assertNotIn("cost", result.reply["usage"])
        call = self.client.chat.call_args.args[0]
        self.assertEqual(call["messages"][1]["content"], QUESTION)
        self.assertIs(call["stream"], False)
        self.assertEqual(call["max_tokens"], 4096)
        self.assertEqual(
            call["provider"],
            {
                "only": ["wafer/us"],
                "order": ["wafer/us"],
                "require_parameters": True,
                "allow_fallbacks": False,
                "max_price": {
                    "prompt": "0.05",
                    "completion": "0.48",
                    "request": "0",
                },
            },
        )
        self.client.endpoint_data.assert_called_once_with(MODEL)
        self.client.generation.assert_called_once_with(REF)
        self.client.chat.assert_called_once()
        audit = json.dumps(result.evidence, ensure_ascii=False)
        for sensitive in (QUESTION, ANSWER.strip(), REF, ENDPOINT, "private analysis"):
            self.assertNotIn(sensitive, audit)
        self.assertNotIn("天空", repr(result))
        self.assertNotIn(QUESTION, repr(prepared))
        with self.assertRaisesRegex(AdapterError, "^request_already_used$"):
            execute(prepared, self.client, endpoint_id=ENDPOINT, sleep=self.sleep)
        self.client.chat.assert_called_once()

    def test_relay_caps_and_request_shape(self):
        for change in (
            {"provider": {"only": ["other"]}},
            {"models": [MODEL]},
            {"model": CANONICAL},
            {"model": []},
            {"max_tokens": 4097},
            {"max_tokens": True},
            {"max_completion_tokens": 8},
            {"stream": True},
            {"stream": 0},
            {"stream_options": {}},
            {"n": True},
            {"n": 2},
            {"messages": [{"role": "tool", "content": "text"}]},
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "text"}]}
                ]
            },
            {"messages": [{"role": "user", "content": "\ud800"}]},
            {"messages": [{"role": "user", "content": "問" * 25000}]},
        ):
            with self.subTest(change=list(change)), self.assertRaises(AdapterError):
                prepare_request(dict(self.body, **change))
        with self.assertRaisesRegex(AdapterError, "request_json"):
            prepare_request(b'{"stream":true,"stream":false}')
        self.body.pop("max_tokens")
        self.assertEqual(prepare_request(self.body).max_output, 1024)
        self.assertEqual(
            prepare_request(dict(self.body, max_completion_tokens=1)).max_output, 1
        )
        self.client.chat.assert_not_called()

    def test_all_pins_agree_with_policy_and_probe(self):
        from token_plan_adapter import _PINS
        from token_plan_policy import _CANONICAL, MODELS
        from token_plan_probe import PINS

        self.assertEqual(set(_PINS), set(MODELS))
        for model in MODELS:
            slug, provider, *rates = PINS[model]
            with self.subTest(model=model):
                self.assertEqual(_PINS[model].canonical, _CANONICAL[model])
                endpoint = dict(
                    self.endpoint,
                    model_id=model,
                    provider_name=provider,
                    tag=slug,
                    pricing=dict(
                        zip(
                            ("prompt", "completion", "input_cache_read"),
                            (str(Decimal(x) / 1_000_000) for x in rates),
                        )
                    ),
                )
                self.client.endpoint_data.return_value = {"endpoints": [endpoint]}
                self.client.chat.side_effect = StatusError(402)
                result = execute(
                    prepare_request(dict(self.body, model=model)),
                    self.client,
                    endpoint_id=ENDPOINT,
                    sleep=self.sleep,
                )
                self.assertEqual(result.evidence["post_calls"], 1)
                self.assertEqual(result.evidence["charge_state"], "unknown")
                provider_args = self.client.chat.call_args.args[0]["provider"]
                self.assertEqual(provider_args["only"], [slug])
                self.assertEqual(provider_args["max_price"]["prompt"], rates[0])
                self.assertEqual(provider_args["max_price"]["completion"], rates[1])
                self.assertEqual(
                    tuple(int(Decimal(rate) * 1000) for rate in rates),
                    _PINS[model].nano,
                )

    def test_preflight_refuses_drift_and_ambiguous_pins(self):
        for change in (
            {"status": True},
            {"tag": "wafer/us/other"},
            {"endpoint_id": "ep-unapproved"},
            {"max_completion_tokens": 4095},
            {"max_prompt_tokens": 100},
            {"pricing": dict(self.endpoint["pricing"], input_cache_write="0.00001")},
            {"pricing": dict(self.endpoint["pricing"], prompt="0.000000051")},
            {"pricing": dict(self.endpoint["pricing"], unknown_price="0")},
        ):
            with self.subTest(change=change):
                self.client.endpoint_data.return_value = {
                    "endpoints": [dict(self.endpoint, **change)]
                }
                self.assertEqual(
                    self.run_adapter().evidence["outcome"], "not_dispatched"
                )
        self.client.endpoint_data.return_value = {
            "endpoints": [self.endpoint, dict(self.endpoint, tag="wafer/us/second")],
        }
        self.assertEqual(self.run_adapter().evidence["reason"], "endpoint_ambiguous")
        self.client.chat.assert_not_called()

    def test_transport_failure_never_replays_chat(self):
        for error in (TimeoutError("private"), StatusError(402), StatusError(503)):
            with self.subTest(error=type(error)):
                self.client.chat.reset_mock()
                self.client.chat.side_effect = error
                result = self.run_adapter()
                self.assertIsNone(result.reply)
                self.assertEqual(result.evidence["outcome"], "unknown_charge")
                self.assertEqual(
                    result.evidence["chat_http_status"], getattr(error, "status", None)
                )
                self.assertFalse(result.evidence["complete_json"])
                self.assertNotIn("private", repr(result))
                self.client.chat.assert_called_once()
        self.client.generation.assert_not_called()

    def test_generation_lookup_only_retries_404(self):
        self.client.generation.side_effect = [
            StatusError(404),
            StatusError(404),
            self.generation,
        ]
        self.assertEqual(self.run_adapter().evidence["outcome"], "verified")
        self.assertEqual(
            self.sleep.call_args_list, [unittest.mock.call(1), unittest.mock.call(2)]
        )
        self.assertEqual(
            [c.args for c in self.client.generation.call_args_list], [(REF,)] * 3
        )
        self.client.chat.assert_called_once()

    def test_exhausted_generation_lookup_keeps_charge_unknown(self):
        self.client.generation.side_effect = StatusError(404)
        result = self.run_adapter()
        self.assertEqual(result.evidence["outcome"], "unknown_charge")
        self.assertEqual(result.evidence["generation_get_calls"], 4)
        self.assertEqual(result.evidence["generation_http_status"], 404)
        self.assertTrue(result.evidence["complete_chat"])
        self.assertIsNone(result.reply)
        self.client.chat.assert_called_once()

    def test_generation_errors_and_wait_interruptions_keep_hold(self):
        self.client.generation.side_effect = StatusError(503)
        result = self.run_adapter()
        self.assertEqual(result.evidence["generation_get_calls"], 1)
        self.assertEqual(result.evidence["outcome"], "unknown_charge")
        self.sleep.assert_not_called()
        self.client.generation.side_effect = StatusError(404)
        self.sleep.side_effect = TimeoutError("private deadline")
        result = self.run_adapter()
        self.assertEqual(result.evidence["reason"], "generation_wait_unconfirmed")
        self.assertEqual(result.evidence["generation_get_calls"], 1)
        self.assertEqual(result.evidence["charge_state"], "unknown")
        self.assertNotIn("private deadline", repr(result))

    def test_chat_metadata_stream_flag_stays_separate_from_generation(self):
        self.chat["openrouter_metadata"] = {"streamed": True, "prompt": QUESTION}
        result = self.run_adapter()
        self.assertIsNone(result.reply)
        self.assertIs(result.evidence["chat_metadata_streamed"], True)
        self.assertIs(result.evidence["provider_streamed"], False)
        self.assertEqual(result.evidence["outcome"], "review_required")
        self.assertNotIn(QUESTION, json.dumps(result.evidence, ensure_ascii=False))

    def test_streamed_complete_json_requires_review(self):
        self.generation["streamed"] = True
        result = self.run_adapter()
        self.assertIsNone(result.reply)
        for key in (
            "complete_json",
            "complete_chat",
            "provider_streamed",
            "provider_attempt_verified",
        ):
            self.assertIs(result.evidence[key], True)
        self.assertIs(result.evidence["stream_requested"], False)
        self.assertEqual(result.evidence["reason"], "provider_streamed_metadata")
        self.assertEqual(result.evidence["outcome"], "review_required")
        self.assertEqual(result.evidence["charge_state"], "verified_generation")

    def test_missing_or_invalid_generation_stream_flag_is_review(self):
        for value in (None, "false", 0):
            with self.subTest(value=value):
                self.generation["streamed"] = value
                self.assertEqual(
                    self.run_adapter().evidence["reason"],
                    "provider_stream_metadata_missing",
                )

    def test_required_single_successful_attempt_and_exact_byok(self):
        for change, reason in (
            ({"provider_responses": None}, "generation_attempt_count"),
            (
                {"provider_responses": [self.attempt, self.attempt]},
                "generation_attempt_count",
            ),
            (
                {"provider_responses": [dict(self.attempt, status=502)]},
                "generation_attempt",
            ),
            (
                {"provider_responses": [dict(self.attempt, endpoint_id="other")]},
                "generation_attempt",
            ),
            (
                {"provider_responses": [dict(self.attempt, model_permaslug=MODEL)]},
                "generation_attempt",
            ),
            ({"provider_responses": [dict(self.attempt, is_byok=0)]}, "attempt_byok"),
            ({"is_byok": None}, "generation_byok"),
            ({"id": "gen-other"}, "generation_id"),
            ({"model": MODEL + "-20261010"}, "generation_identity"),
        ):
            with self.subTest(reason=reason):
                self.client.generation.return_value = dict(self.generation, **change)
                result = self.run_adapter()
                self.assertEqual(result.evidence["reason"], reason)
                self.assertEqual(result.evidence["charge_state"], "unknown")
                self.assertIsNone(result.reply)

    def test_native_missing_mismatch_and_unknown_charge(self):
        for change, reason in (
            ({"native_tokens_prompt": None}, "generation_native_usage"),
            ({"native_tokens_prompt": 3}, "generation_native_usage"),
            ({"native_tokens_cached": None}, "generation_native_cache"),
            ({"total_cost": COST + Decimal("0.000000001")}, "charge_mismatch"),
            ({"unexpected_fee": Decimal("0.000001")}, "unknown_charge_fields"),
            ({"total_cost": None}, "generation_cost"),
        ):
            with self.subTest(change=change):
                self.client.generation.return_value = dict(self.generation, **change)
                result = self.run_adapter()
                self.assertEqual(result.evidence["reason"], reason)
                self.assertEqual(result.evidence["outcome"], "unknown_charge")
                self.assertIsNone(result.reply)

    def test_unknown_chat_cost_fields_and_invalid_completion(self):
        usage = self.chat["usage"]
        for change, reason in (
            ({"cost": None}, "reply_cost"),
            ({"is_byok": 0}, "reply_byok"),
            ({"cost_details": {"charge_elsewhere": "0"}}, "unknown_charge_fields"),
            (
                {
                    "prompt_tokens_details": {
                        "cached_tokens": 2,
                        "cache_write_tokens": 1,
                    }
                },
                "reply_cache",
            ),
            ({"unknown_field": 0}, "unknown_charge_fields"),
        ):
            with self.subTest(change=change):
                self.chat["usage"] = dict(usage, **change)
                result = self.run_adapter()
                self.assertEqual(result.evidence["reason"], reason)
                self.assertEqual(result.evidence["charge_state"], "unknown")
        self.chat["usage"] = usage
        for finish in ("length", "tool_calls", "content_filter"):
            self.chat["choices"][0]["finish_reason"] = finish
            self.assertEqual(self.run_adapter().evidence["reason"], "reply_finish")
        self.client.generation.assert_not_called()

    def test_explicit_zero_chat_cache_allows_null_native_cache(self):
        self.chat["usage"]["prompt_tokens_details"]["cached_tokens"] = 0
        self.chat["usage"]["cost"] = Decimal("0.00000146")
        self.generation["total_cost"] = Decimal("0.00000146")
        self.generation["native_tokens_cached"] = None
        self.assertEqual(self.run_adapter().evidence["outcome"], "verified")
        self.generation.pop("native_tokens_cached")
        self.assertEqual(
            self.run_adapter().evidence["reason"], "generation_native_cache"
        )


if __name__ == "__main__":
    # No fake client in this suite can reach a real socket.
    with patch("socket.socket", side_effect=AssertionError("offline only")):
        unittest.main()
