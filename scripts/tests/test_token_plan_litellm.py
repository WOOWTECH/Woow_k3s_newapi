import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_plan_litellm import AdapterError, build_request, validate_response

# The approved probe's exact aliases, endpoint slugs, display names and wire caps.
APPROVED = (
    ("deepseek/deepseek-v4.1-flash", "wafer/us", "Wafer", "0.05", "0.48"),
    ("z-ai/glm-5.3-flash", "z-ai/fp8", "Z.AI", "0.15", "0.50"),
    ("minimax/minimax-m3", "minimax", "Minimax", "0.30", "1.20"),
)
MODEL, SLUG, PROVIDER, _, _ = APPROVED[0]
RESPONSE_ID = "gen-test-123"
TEXT = "synthetic assistant reply"


def reply(model=MODEL, provider=PROVIDER):
    return {
        "id": RESPONSE_ID,
        "model": model,
        "provider": provider,
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": TEXT},
            }
        ],
        "usage": {
            "prompt_tokens": 30,
            "completion_tokens": 5,
            "total_tokens": 35,
            "prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
            "cost": 0.00001,
            "is_byok": False,
        },
    }


class RequestTests(unittest.TestCase):
    def test_exact_routes_caps_and_retry_settings(self):
        for model, slug, _, prompt, completion in APPROVED:
            with self.subTest(model=model):
                messages = [{"role": "user", "content": "synthetic prompt"}]
                request = build_request(model, messages, 64)
                reasoning = (
                    {"enabled": False}
                    if model == MODEL
                    else {"effort": "low", "exclude": True}
                )
                self.assertEqual(
                    json.loads(json.dumps(request)),
                    {
                        "model": model,
                        "messages": messages,
                        "max_tokens": 64,
                        "stream": False,
                        "num_retries": 0,
                        "disable_fallbacks": True,
                        "provider": {
                            "only": [slug],
                            "order": [slug],
                            "allow_fallbacks": False,
                            "require_parameters": True,
                            "max_price": {
                                "prompt": prompt,
                                "completion": completion,
                                "request": "0",
                            },
                        },
                        "reasoning": reasoning,
                    },
                )
                self.assertIs(request["stream"], False)
                self.assertIs(request["disable_fallbacks"], True)
                self.assertIs(type(request["num_retries"]), int)

    def test_caller_mutations_do_not_change_messages_or_pins(self):
        messages = [{"role": "user", "content": "original"}]
        request = build_request(MODEL, messages, 16)
        messages[0]["content"] = "changed"
        pin = request["provider"]
        pin["only"].append("other")
        pin["max_price"]["prompt"] = "42"
        self.assertEqual(request["messages"][0]["content"], "original")
        second = build_request(MODEL, messages, 16)["provider"]
        self.assertEqual(second["only"], [SLUG])
        self.assertEqual(second["max_price"]["prompt"], "0.05")

    def test_rejects_alias_variants_and_non_text_or_unbounded_requests(self):
        valid = [{"role": "user", "content": "synthetic text"}]
        for model, messages, limit in (
            ("openrouter/" + MODEL, valid, 16),
            (MODEL.upper(), valid, 16),
            (MODEL + "-20260910", valid, 16),
            (MODEL + " ", valid, 16),
            (MODEL, [], 16),
            (MODEL, valid, True),
            (MODEL, valid, 0),
            (MODEL, valid, 4097),
            (MODEL, valid, "16"),
            (MODEL, [{"role": "tool", "content": "synthetic"}], 16),
            (
                MODEL,
                [{"role": "user", "content": [{"type": "text", "text": "synthetic"}]}],
                16,
            ),
            (MODEL, [{"role": "user", "content": "text", "provider": "other"}], 16),
            (MODEL, [{"role": "user", "content": "é" * 33_000}], 16),
        ):
            with (
                self.subTest(model=model, limit=limit, messages_count=len(messages)),
                self.assertRaises(AdapterError),
            ):
                build_request(model, messages, limit)


class ResponseTests(unittest.TestCase):
    def test_counts_and_id_digest_only_without_mutating_the_response(self):
        for model, slug, provider, _, _ in APPROVED:
            with self.subTest(model=model):
                raw = reply(model, provider)
                raw["openrouter_metadata"] = {
                    "endpoint_tag": slug,
                    "provider": provider,
                }
                raw["_hidden_params"] = {"custom_llm_provider": "openrouter"}
                before = copy.deepcopy(raw)
                result = validate_response(model, raw)
                self.assertEqual(
                    result,
                    {
                        "prompt_tokens": 30,
                        "completion_tokens": 5,
                        "total_tokens": 35,
                        "cache_read": 3,
                        "cache_write": 0,
                        "response_id_sha256": hashlib.sha256(
                            RESPONSE_ID.encode("ascii")
                        ).hexdigest(),
                    },
                )
                self.assertEqual(raw, before)

    def test_requires_exact_model_and_preserved_pin_evidence(self):
        for changes in (
            {"model": APPROVED[1][0]},
            {"model": MODEL + "-20260910"},
            {"model": "openrouter/" + MODEL},
            {"provider": None},
            {"provider": "wafer"},
            {"provider": APPROVED[1][2]},
            {"provider_slug": SLUG + "/other"},
            {"endpoint_tag": "wafer"},
            {"openrouter_metadata": {"provider": "other"}},
            {"openrouter_metadata": {"endpoint_slug": "wafer/eu"}},
            {"_hidden_params": {"custom_llm_provider": "custom"}},
            {"fallback": True},
            {"openrouter_metadata": {"used_fallback": True}},
            {"service_tier": "priority"},
            {"object": "chat.completion.chunk"},
            {"streamed": True},
            {"stream": "false"},
            {"is_byok": True},
            {"error": {"message": "synthetic provider error"}},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(AdapterError, "^reply_route$"),
            ):
                validate_response(MODEL, {**reply(), **changes})
        raw = reply()
        del raw["provider"]
        with self.assertRaisesRegex(AdapterError, "^reply_route$"):
            validate_response(MODEL, raw)

    def test_rejects_bad_ids_and_never_puts_raw_input_in_errors(self):
        for invalid in (
            None,
            "raw-sensitive-marker",
            "gen-injected\nnewline",
            "gen-" + "x" * 125,
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(AdapterError, "^reply_id$"),
            ):
                validate_response(MODEL, {**reply(), "id": invalid})

    def test_rejects_choices_that_do_not_represent_one_completed_text_reply(self):
        original = reply()["choices"][0]
        for choices in (
            [],
            [original, original],
            [{**original, "index": False}],
            [{**original, "finish_reason": "length"}],
            [{**original, "delta": {"content": "chunk"}}],
            [{**original, "message": {"role": "assistant", "content": " "}}],
            [
                {
                    **original,
                    "message": {
                        "role": "assistant",
                        "content": "x",
                        "tool_calls": [{}],
                    },
                }
            ],
            [
                {
                    **original,
                    "message": {"role": "assistant", "content": [{"text": "part"}]},
                }
            ],
        ):
            with self.subTest(choices=choices), self.assertRaises(AdapterError):
                validate_response(MODEL, {**reply(), "choices": choices})

    def test_rejects_malformed_usage_or_unsupported_usage_dimensions(self):
        for changes in (
            {"prompt_tokens": True},
            {"completion_tokens": 0},
            {"completion_tokens": 4097},
            {"total_tokens": 36},
            {"prompt_tokens": 65536, "total_tokens": 65541},
            {"prompt_tokens_details": None},
            {"prompt_tokens_details": {"cached_tokens": 31}},
            {"prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 1}},
            {"prompt_tokens_details": {"cached_tokens": 3, "audio_tokens": 1}},
            {"completion_tokens_details": {"reasoning_tokens": 1}},
            {"server_tool_use": {"web_search_requests": 1}},
            {"unknown_meter": 0},
            {"is_byok": True},
        ):
            raw = reply()
            raw["usage"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(AdapterError):
                validate_response(MODEL, raw)

    def test_optional_cache_write_defaults_to_zero_and_reasoning_is_bounded(self):
        model, _, provider, _, _ = APPROVED[1]
        raw = reply(model, provider)
        del raw["usage"]["prompt_tokens_details"]["cache_write_tokens"]
        raw["usage"]["completion_tokens_details"]["reasoning_tokens"] = 4
        self.assertEqual(validate_response(model, raw)["cache_write"], 0)
        raw["usage"]["completion_tokens_details"]["reasoning_tokens"] = 5
        with self.assertRaisesRegex(AdapterError, "^reply_reasoning$"):
            validate_response(model, raw)

    def test_live_detail_fields_accept_zero_or_null_without_changing_counts(self):
        expected = validate_response(MODEL, reply())
        for value in (0, None):
            raw = reply()
            raw["usage"].update(
                cache_creation_tokens=value,
                image_tokens=value,
                prompt_tokens_details={
                    "cached_tokens": 3,
                    "cache_write_tokens": value,
                    "cache_creation_tokens": value,
                    "audio_tokens": value,
                    "video_tokens": value,
                },
                completion_tokens_details={
                    "reasoning_tokens": 0,
                    "audio_tokens": value,
                    "image_tokens": value,
                    "video_tokens": value,
                    "accepted_prediction_tokens": value,
                },
                server_tool_use_details={"web_search_requests": value},
            )
            with self.subTest(value=value):
                self.assertEqual(validate_response(MODEL, raw), expected)

    def test_known_extra_counters_reject_nonzero_or_wrong_types(self):
        for section, key in (
            (None, "cache_creation_tokens"),
            (None, "image_tokens"),
            ("prompt_tokens_details", "cache_creation_tokens"),
            ("prompt_tokens_details", "cache_write_tokens"),
            ("completion_tokens_details", "image_tokens"),
            ("completion_tokens_details", "video_tokens"),
        ):
            for value in (1, -1, False, 0.0, "0"):
                raw = reply()
                usage = raw["usage"]
                (usage if section is None else usage[section])[key] = value
                with (
                    self.subTest(section=section, key=key, value=value),
                    self.assertRaises(AdapterError),
                ):
                    validate_response(MODEL, raw)

    def test_unknown_nested_counters_still_fail_even_at_zero_or_null(self):
        for section in (
            "prompt_tokens_details",
            "completion_tokens_details",
            "server_tool_use_details",
        ):
            for value in (0, None):
                raw = reply()
                raw["usage"].setdefault(section, {})["unknown_meter"] = value
                with (
                    self.subTest(section=section, value=value),
                    self.assertRaisesRegex(AdapterError, "^reply_usage$"),
                ):
                    validate_response(MODEL, raw)


if __name__ == "__main__":
    unittest.main()
