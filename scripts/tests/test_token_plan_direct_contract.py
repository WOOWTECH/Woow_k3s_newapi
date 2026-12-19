"""Offline unit tests for the two-alias direct LiteLLM text contract."""

import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from token_plan_direct_contract import (
    MAX_CONTEXT,
    MAX_OUTPUT,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    AdapterError,
    BilledRefusal,
    PreparedRequest,
    prepare_request,
    validate_response,
    verify_billing,
)

OPUS = "woowtech-ai-claude-opus-5-5"
SONNET = "woowtech-ai-claude-sonnet-5-5"


def request(model=OPUS, **fields):
    return {
        "model": model,
        "messages": [{"role": "user", "content": "fixture"}],
        **fields,
    }


def response(model=OPUS, *, prompt=27, output=4, content="答覆", **fields):
    return {
        "id": "chatcmpl-offline",
        "created": 1,
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "total_tokens": prompt + output,
        },
        **fields,
    }


class RequestTests(unittest.TestCase):
    def test_payload_and_cost_reserve_for_both_aliases(self):
        for model, input_rate, output_rate in (
            (OPUS, 8000, 20_000),
            (SONNET, 3000, 15_000),
        ):
            for limit_field, limit in (
                (None, MAX_OUTPUT),
                ("max_tokens", 1),
                ("max_completion_tokens", 23),
            ):
                with self.subTest(model=model, limit_field=limit_field):
                    fields = {limit_field: limit} if limit_field else {}
                    body = request(model, stream=False, n=1, **fields)
                    prepared = prepare_request(json.dumps(body).encode())
                    self.assertIsInstance(prepared, PreparedRequest)
                    self.assertEqual(
                        (prepared.model, prepared.max_output), (model, limit)
                    )
                    self.assertEqual(
                        prepared.max_cost_nano,
                        (8192 - limit) * input_rate + limit * output_rate,
                    )
                    self.assertEqual(
                        prepared.payload(),
                        {
                            "model": model,
                            "messages": body["messages"],
                            "max_tokens": limit,
                            "stream": False,
                            "num_retries": 0,
                            "disable_fallbacks": True,
                        },
                    )

    def test_payload_copies_messages_and_repr_hides_content(self):
        data = request(
            messages=[
                {"role": role, "content": "private-marker"}
                for role in ("system", "developer", "user", "assistant")
            ]
        )
        prepared = prepare_request(data)
        data["messages"][0]["content"] = "changed"
        prepared.payload()["messages"][1]["content"] = "different"
        self.assertEqual(
            [msg["content"] for msg in prepared.payload()["messages"]],
            ["private-marker"] * 4,
        )
        self.assertNotIn("private-marker", repr(prepared))

    def test_prompt_budget_uses_utf8_bytes_and_framing(self):
        room = MAX_CONTEXT - MAX_OUTPUT - 12
        for model in (OPUS, SONNET):
            for content in ("x" * room, "好" * (room // 3) + "x" * (room % 3)):
                body = request(model, messages=[{"role": "user", "content": content}])
                self.assertEqual(prepare_request(body).max_output, MAX_OUTPUT)
                body["messages"][0]["content"] += "x"
                with self.assertRaisesRegex(AdapterError, "^prompt_budget$"):
                    prepare_request(body)

    def test_rejects_bad_requests_without_echoing_input(self):
        for body in (
            None,
            [],
            "private-marker",
            b"{",
            b"\xff",
            b"[" * 2000,
            b'{"model":"private-marker","model":"duplicate"}',
            b'{"n":NaN}',
            b'{"max_tokens":1e999}',
            b" " * (MAX_REQUEST_BYTES + 1),
            request(model="private-marker"),
            request(model=[]),
            request(model=OPUS.upper()),
            request(stream=True),
            request(stream=0),
            request(stream_options={}),
            request(n=True),
            request(n=2),
            request(n=None),
            request(max_tokens=0),
            request(max_tokens=1025),
            request(max_tokens=True),
            request(max_tokens=1, max_completion_tokens=1),
            request(max_completion_tokens=1.0),
            request(tools=[]),
            request(num_retries=0),
            request(disable_fallbacks=True),
            request(messages=[]),
            request(messages=[{"role": "user", "content": ""}] * 257),
            request(messages=[{"role": [], "content": "private-marker"}]),
            request(messages=[{"role": "tool", "content": "private-marker"}]),
            request(messages=[{"role": "user", "content": []}]),
            request(messages=[{"role": "user", "content": "\ud800"}]),
            request(messages=[{"role": "user", "content": "x", "cache_control": {}}]),
        ):
            with self.assertRaises(AdapterError) as exc:
                prepare_request(body)
            self.assertNotIn("private-marker", str(exc.exception))


class ResponseTests(unittest.TestCase):
    def test_explicit_zero_cache_windows_are_safe_and_not_published(self):
        for model, cost in ((OPUS, 168_000), (SONNET, 0)):
            good = {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}
            raw = response(model, output=3)
            prepared = prepare_request(request(model))
            field = "cache_creation_token_details"
            details = {
                "cached_tokens": 0,
                "text_tokens": 27,
                "cache_write_tokens": 0,
                "cache_creation_tokens": 0,
                field: good,
            }
            raw["usage"]["prompt_tokens_details"] = details
            result = validate_response(prepared, raw, cost)
            self.assertNotIn(field, result["usage"]["prompt_tokens_details"])
            for bad in [
                None,
                [],
                {},
                {**good, "extra": 0},
                {**good, "ephemeral_1h_input_tokens": 1},
                {**good, "ephemeral_5m_input_tokens": False},
                {"ephemeral_1h_input_tokens": 0},
            ]:
                details[field] = bad
                with self.assertRaises(AdapterError):
                    validate_response(prepared, raw, cost)

    def test_redacted_receipt_usage_for_both_aliases(self):
        # Both redacted receipts in ship/direct-ai-1217 contain these counters.
        # The Opus receipt omits the charge, so use the configured rates.
        usage = {
            "prompt_tokens": 27,
            "completion_tokens": 4,
            "total_tokens": 31,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "prompt_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "cache_creation_tokens": 0,
                "text_tokens": 27,
            },
            "completion_tokens_details": {"reasoning_tokens": 0, "text_tokens": 4},
        }
        for model, cost in ((OPUS, 188_000), (SONNET, 0)):
            with self.subTest(model=model):
                raw = response(model, usage=usage)
                raw.update(
                    inference_geo="example",
                    speed="standard",
                    service_tier="standard",
                    system_fingerprint=None,
                )
                before = deepcopy(raw)
                actual = validate_response(prepare_request(request(model)), raw, cost)
                self.assertEqual(raw, before)
                self.assertEqual(
                    actual,
                    response(
                        model,
                        usage={
                            "prompt_tokens": 27,
                            "completion_tokens": 4,
                            "total_tokens": 31,
                            "prompt_tokens_details": {"cached_tokens": 0},
                            "completion_tokens_details": {"reasoning_tokens": 0},
                        },
                    ),
                )

    def test_cache_reads_and_exact_nano_cost(self):
        prepared = prepare_request(request())
        usage = response()["usage"]
        cost = 24 * 4000 + 3 * 200 + 4 * 20_000
        for details in (
            {"cache_read_input_tokens": 3},
            {"prompt_tokens_details": {"cached_tokens": 3}},
            {
                "cache_read_input_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 3},
            },
        ):
            with self.subTest(details=details):
                raw = response(usage=usage | details)
                safe = validate_response(prepared, raw, cost)
                self.assertEqual(
                    safe["usage"]["prompt_tokens_details"], {"cached_tokens": 3}
                )
                for bad in (
                    cost - 1,
                    cost + 1,
                    str(cost),
                    float(cost),
                    True,
                    None,
                    -1,
                    prepared.max_cost_nano + 1,
                ):
                    with self.assertRaisesRegex(AdapterError, "^cost$"):
                        validate_response(prepared, raw, bad)
        raw = response(
            usage=usage
            | {
                "cache_read_input_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 4},
            }
        )
        with self.assertRaisesRegex(AdapterError, "^usage$"):
            validate_response(prepared, raw, cost)

    def test_sonnet_is_zero_metered_and_still_bounded(self):
        prepared = prepare_request(request(SONNET, max_tokens=8))
        raw = response(SONNET, prompt=8184, output=8)
        self.assertEqual(validate_response(prepared, raw, 0), raw)
        for cost in (1, False, prepared.max_cost_nano):
            with self.assertRaisesRegex(AdapterError, "^cost$"):
                validate_response(prepared, raw, cost)
        for prompt, output in ((8185, 8), (8183, 9)):
            with self.assertRaisesRegex(AdapterError, "^usage$"):
                validate_response(
                    prepared, response(SONNET, prompt=prompt, output=output), 0
                )

    def test_rejects_writes_and_malformed_usage(self):
        usage = response()["usage"]
        bad = [
            None,
            [],
            {},
            usage | {"total_tokens": 30},
            usage | {"total_tokens": True},
            usage | {"prompt_tokens": 0, "total_tokens": 4},
            usage | {"completion_tokens": 0, "total_tokens": 27},
            usage | {"completion_tokens": 4.0},
            usage | {"cache_creation_input_tokens": 1},
            usage | {"cache_write_input_tokens": 1},
            usage | {"cache_creation_input_tokens": False},
            usage | {"cache_read_input_tokens": 28},
            usage | {"cache_read_input_tokens": -1},
            usage | {"cache_read_input_tokens": None},
            usage | {"prompt_tokens_details": []},
            usage | {"prompt_tokens_details": {"cache_creation_tokens": 1}},
            usage | {"prompt_tokens_details": {"cache_write_tokens": 1}},
            usage | {"prompt_tokens_details": {"cached_tokens": True}},
            usage | {"prompt_tokens_details": {"text_tokens": 28}},
            usage | {"prompt_tokens_details": {"audio_tokens": 1}},
            usage | {"completion_tokens_details": {"accepted_prediction_tokens": 1}},
            usage | {"completion_tokens_details": {"reasoning_tokens": 4}},
            usage
            | {"completion_tokens_details": {"reasoning_tokens": 1, "text_tokens": 4}},
            usage | {"unexpected_counter": 0},
        ]
        for model, cost in ((OPUS, 188_000), (SONNET, 0)):
            prepared = prepare_request(request(model))
            for counters in bad:
                with (
                    self.subTest(model=model, usage=counters),
                    self.assertRaisesRegex(AdapterError, "^usage$"),
                ):
                    validate_response(prepared, response(model, usage=counters), cost)

    def test_response_shape_and_text_limits(self):
        prepared = prepare_request(request())
        good = response()
        choice = good["choices"][0]
        bad = [
            None,
            [],
            response(SONNET),
            response(model="private-marker"),
            response(created=True),
            response(created=-1),
            response(id="contains spaces"),
            response(id="x" * 201),
            response(object="chat.completion.chunk"),
            response(error={"message": "private-marker"}),
            response(service_tier={}),
            response(choices=[]),
            response(choices=[choice, choice]),
            response(choices=[choice | {"index": False}]),
            response(choices=[choice | {"finish_reason": "tool_calls"}]),
            response(choices=[choice | {"logprobs": {}}]),
            response(
                choices=[
                    choice | {"message": {"role": "user", "content": "private-marker"}}
                ]
            ),
            response(
                choices=[choice | {"message": choice["message"] | {"tool_calls": [{}]}}]
            ),
            response(content=None),
            response(content="\ud800"),
            response(content="好" * (MAX_RESPONSE_BYTES // 3 + 1)),
            response(content="x" * MAX_RESPONSE_BYTES),
            response(content="\x00" * (MAX_RESPONSE_BYTES // 6 + 1)),
        ]
        for raw in bad:
            with self.assertRaises(AdapterError) as exc:
                validate_response(prepared, raw, 188_000)
            self.assertNotIn("private-marker", str(exc.exception))
        with self.assertRaisesRegex(AdapterError, "^prepared_request$"):
            validate_response(None, good, 188_000)

    def test_anthropic_pair_strips_private_fields_and_keeps_reasoning_usage(self):
        # The direct-pair-1217 receipts retain field names and token counts.
        # Private text and thinking block values here are synthetic.
        for model, reasoning, cost in ((OPUS, 8, 332_000), (SONNET, 0, 0)):
            with self.subTest(model=model):
                raw = response(model, prompt=28, output=reasoning + 3)
                raw["usage"].update(
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                    inference_geo="global",
                    service_tier="standard",
                    speed="standard",
                    prompt_tokens_details={
                        "cache_creation_tokens": 0,
                        "cache_write_tokens": 0,
                        "cached_tokens": 0,
                        "text_tokens": 28,
                    },
                    completion_tokens_details={
                        "reasoning_tokens": reasoning,
                        "text_tokens": 3,
                    },
                )
                msg = raw["choices"][0]["message"]
                msg["provider_specific_fields"] = {
                    "citations": None,
                    "debug": "private-marker",
                }
                if reasoning:
                    msg["reasoning_content"] = "private-marker"
                    msg["thinking_blocks"] = [
                        {
                            "type": "thinking",
                            "thinking": "private-marker",
                            "signature": "sig",
                        },
                        {"type": "redacted_thinking", "data": "private-marker"},
                    ]
                before = deepcopy(raw)
                safe = validate_response(prepare_request(request(model)), raw, cost)
                self.assertEqual(
                    safe["choices"][0]["message"],
                    {"role": "assistant", "content": "答覆"},
                )
                self.assertEqual(
                    safe["usage"],
                    {
                        "prompt_tokens": 28,
                        "completion_tokens": reasoning + 3,
                        "total_tokens": 31 + reasoning,
                        "prompt_tokens_details": {"cached_tokens": 0},
                        "completion_tokens_details": {"reasoning_tokens": reasoning},
                    },
                )
                self.assertNotIn("private-marker", json.dumps(safe))
                self.assertEqual(raw, before)

    def test_empty_public_answer_is_rejected_even_with_thinking(self):
        prepared = prepare_request(request())
        for content in ("", "  \n", "　"):
            with (
                self.subTest(content=content),
                self.assertRaisesRegex(AdapterError, "^response_text$"),
            ):
                raw = response(content=content)
                raw["choices"][0]["message"]["reasoning_content"] = "private-marker"
                validate_response(prepared, raw, 188_000)

    def test_thinking_only_reply_cut_off_at_the_limit_is_an_empty_answer(self):
        # 2026-12-19 07:33 Taipei: a 48-token Opus call spent every output
        # token on thinking. LiteLLM billed US$0.001068 and returned null text
        # with finish_reason "length". Refusing it left the hold pending.
        prepared = prepare_request(request(max_tokens=48))
        for content, reasoning in ((None, 48), ("", 48), ("  \n", 47)):
            with self.subTest(content=content):
                raw = response(prompt=27, output=48, content=content)
                raw["choices"][0]["finish_reason"] = "length"
                raw["usage"]["completion_tokens_details"] = {
                    "reasoning_tokens": reasoning,
                    "text_tokens": 48 - reasoning,
                }
                message = raw["choices"][0]["message"]
                message["reasoning_content"] = "private-marker"
                message["thinking_blocks"] = [
                    {"type": "thinking", "thinking": "private-marker", "signature": "s"}
                ]
                before = deepcopy(raw)
                safe = validate_response(prepared, raw, 1_068_000)
                self.assertEqual(raw, before)
                self.assertEqual(
                    safe["choices"],
                    [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "" if content is None else content,
                            },
                            "finish_reason": "length",
                        }
                    ],
                )
                self.assertEqual(
                    safe["usage"]["completion_tokens_details"],
                    {"reasoning_tokens": raw["usage"]["completion_tokens_details"][
                        "reasoning_tokens"
                    ]},
                )
                self.assertNotIn("private-marker", json.dumps(safe))
        all_thinking = response(prompt=27, output=48, content="")
        all_thinking["choices"][0]["finish_reason"] = "length"
        all_thinking["usage"]["completion_tokens_details"] = {"reasoning_tokens": 48}
        self.assertEqual(
            validate_response(prepared, all_thinking, 1_068_000)["usage"],
            {
                "prompt_tokens": 27,
                "completion_tokens": 48,
                "total_tokens": 75,
                "completion_tokens_details": {"reasoning_tokens": 48},
            },
        )

    def test_only_a_cut_off_reply_may_be_empty_or_all_reasoning(self):
        prepared = prepare_request(request(max_tokens=48))
        cases = []
        for finish in ("stop", "content_filter"):
            for content in (None, "", "  \n"):
                cases.append((finish, content, 47, "response_text"))
            # A public answer still needs at least one text token.
            cases.append((finish, "答覆", 48, "usage"))
        for content in (0, False, [], {}, ["答覆"], {"text": "答覆"}):
            cases.append(("length", content, 47, "response_text"))
        cases += [
            ("length", "答覆", 48, "usage"),
            ("length", "  \n", 48, "usage"),
            ("length", None, 49, "usage"),
            ("length", "", 49, "usage"),
        ]
        for finish, content, reasoning, code in cases:
            with self.subTest(finish=finish, content=content, reasoning=reasoning):
                raw = response(prompt=27, output=48, content=content)
                raw["choices"][0]["finish_reason"] = finish
                raw["usage"]["completion_tokens_details"] = {
                    "reasoning_tokens": reasoning
                }
                with self.assertRaisesRegex(AdapterError, f"^{code}$"):
                    validate_response(prepared, raw, 1_068_000)
        cut = response(prompt=27, output=48, content=None)
        cut["choices"][0]["finish_reason"] = "length"
        for fields, code in (
            ({"tool_calls": [{"id": "private-marker"}]}, "response_message"),
            ({"refusal": "private-marker"}, "response_message"),
            ({"reasoning_content": {"x": "private-marker"}}, "response_metadata"),
        ):
            raw = deepcopy(cut)
            raw["choices"][0]["message"].update(fields)
            with self.assertRaisesRegex(AdapterError, f"^{code}$") as error:
                validate_response(prepared, raw, 1_068_000)
            self.assertNotIn("private-marker", str(error.exception))
        for cost in (1_067_999, 1_068_001):
            with self.assertRaisesRegex(AdapterError, "^cost$"):
                validate_response(prepared, cut, cost)

    def test_cut_off_reply_usage_details_may_be_absent_or_split(self):
        prepared = prepare_request(request(max_tokens=48))
        for details in (None, {}, {"reasoning_tokens": 40, "text_tokens": 8}):
            with self.subTest(details=details):
                raw = response(prompt=27, output=48, content=None)
                raw["choices"][0]["finish_reason"] = "length"
                if details is not None:
                    raw["usage"]["completion_tokens_details"] = details
                safe = validate_response(prepared, raw, 1_068_000)
                self.assertEqual(safe["choices"][0]["message"]["content"], "")
        # Known limit: a null count is refused. validate_cost refuses it first;
        # LiteLLM is expected to omit unknown counts rather than send null
        # (not verified against a live response).
        raw = response(prompt=27, output=48, content=None)
        raw["choices"][0]["finish_reason"] = "length"
        raw["usage"]["completion_tokens_details"] = {"reasoning_tokens": None}
        with self.assertRaisesRegex(AdapterError, "^usage$"):
            validate_response(prepared, raw, 1_068_000)

    def test_billing_half_verifies_replies_the_text_contract_refuses(self):
        prepared = prepare_request(request(max_tokens=48))
        refused = []
        for finish, content, reasoning, extra in (
            ("stop", "", 47, {}),
            ("content_filter", None, 0, {}),
            ("stop", "答覆", 48, {}),
            ("stop", "答覆", 47, {"tool_calls": [{"id": "private-marker"}]}),
            ("stop", "答覆", 47, {"reasoning_content": {"x": "private-marker"}}),
            ("stop", "答覆", 47, {"provider_specific_fields": {"c": float("nan")}}),
        ):
            raw = response(prompt=27, output=48, content=content)
            raw["choices"][0]["finish_reason"] = finish
            raw["choices"][0]["message"].update(extra)
            raw["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning}
            refused.append(raw)
        unknown_key = response(prompt=27, output=48)
        unknown_key["new_litellm_field"] = "private-marker"
        refused.append(unknown_key)
        for raw in refused:
            with self.subTest(raw=raw["choices"][0]):
                with self.assertRaises(AdapterError):
                    validate_response(prepared, raw, 1_068_000)
                before = deepcopy(raw)
                response_id, usage = verify_billing(prepared, raw, 1_068_000)
                self.assertEqual(raw, before)
                self.assertEqual(response_id, "chatcmpl-offline")
                self.assertEqual(
                    {k: usage[k] for k in ("prompt_tokens", "completion_tokens")},
                    {"prompt_tokens": 27, "completion_tokens": 48},
                )
                self.assertNotIn("private-marker", json.dumps(usage))

    def test_billing_half_refuses_what_it_cannot_verify(self):
        prepared = prepare_request(request(max_tokens=48))
        good = response(prompt=27, output=48, content="")
        cases = [
            (good, 1_067_999, "cost"),
            (good, prepared.max_cost_nano + 1, "cost"),
            (response(SONNET, prompt=27, output=48), 1_068_000, "response_identity"),
            (response(prompt=27, output=48, id="has space"), 1_068_000, "response_identity"),
            (response(prompt=27, output=48, object="chat.completion.chunk"), 1_068_000,
             "response_identity"),
            (response(prompt=27, output=49), 1_088_000, "usage"),
            (response(prompt=27, output=48, usage={"prompt_tokens": 27}), 1_068_000, "usage"),
            ([], 1_068_000, "response_shape"),
        ]
        over = response(prompt=27, output=48, content="")
        over["usage"]["completion_tokens_details"] = {"reasoning_tokens": 49}
        cases.append((over, 1_068_000, "usage"))
        written = response(prompt=27, output=48, content="")
        written["usage"]["cache_creation_input_tokens"] = 1
        cases.append((written, 1_068_000, "usage"))
        for raw, cost, code in cases:
            with self.subTest(code=code, cost=cost), self.assertRaisesRegex(
                AdapterError, f"^{code}$"
            ):
                verify_billing(prepared, raw, cost)
        with self.assertRaisesRegex(AdapterError, "^prepared_request$"):
            verify_billing(None, good, 1_068_000)

    def test_billed_refusal_keeps_the_code_and_hides_the_receipt(self):
        receipt = object()
        error = BilledRefusal("response_text", receipt)
        self.assertIsInstance(error, AdapterError)
        self.assertEqual((str(error), error.args), ("response_text", ("response_text",)))
        self.assertIs(error.receipt, receipt)

    def test_private_metadata_is_bounded_and_cannot_carry_tool_calls(self):
        prepared = prepare_request(request())
        cyclic = []
        cyclic.append(cyclic)
        for fields, code in (
            ({"reasoning_content": {}}, "response_metadata"),
            ({"reasoning_content": "x" * MAX_RESPONSE_BYTES}, "response_metadata"),
            ({"thinking_blocks": {}}, "response_metadata"),
            ({"thinking_blocks": cyclic}, "response_metadata"),
            (
                {"thinking_blocks": [{"type": "tool_use", "name": "private-marker"}]},
                "response_message",
            ),
            (
                {
                    "provider_specific_fields": {
                        "tool_calls": [{"id": "private-marker"}]
                    }
                },
                "response_message",
            ),
            ({"provider_specific_fields": {"cost": float("nan")}}, "response_size"),
            (
                {
                    "tool_calls": [{"id": "private-marker"}],
                    "reasoning_content": "allowed",
                },
                "response_message",
            ),
            ({"function_call": {"name": "private-marker"}}, "response_message"),
        ):
            raw = response()
            raw["choices"][0]["message"].update(fields)
            with self.assertRaisesRegex(AdapterError, f"^{code}$") as error:
                validate_response(prepared, raw, 188_000)
            self.assertNotIn("private-marker", str(error.exception))


if __name__ == "__main__":
    unittest.main()
