"""Gemini 3.5 Flash through the private bridge: svc203's single Vertex deployment.

Replies come from phase1b/resp (LiteLLM 1.104.0 pod copy + chart 0.3.19, synthetic Vertex
bodies). The cost headers were rerun offline through LiteLLM's own cost path; every
recomputed total equals the captured x-litellm-response-cost.
"""

import io
import json
import sys
import unittest
from contextlib import closing, contextmanager, redirect_stderr
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_direct_client as client
import token_plan_direct_contract as contract
import token_plan_direct_price as price
import token_plan_direct_service as service
import token_plan_direct_wire as wire
from token_plan_direct_budget import Budget
from token_plan_direct_contract import (
    AdapterError,
    BilledRefusal,
    prepare_request,
    validate_response,
    verify_billing,
)

GEMINI = "gemini-3.5-flash"
OPUS = "woowtech-ai-claude-opus-5-5"
SONNET = "woowtech-ai-claude-sonnet-5-5"
KEY = "sk-fixture-virtual-key-0001"
IP = "10.42.7.11"
FIXTURES = json.loads(
    (Path(__file__).parent / "token_plan_fixtures" / "direct-gemini-svc203.json").read_text()
)["replies"]
CAPTURED = {row["scenario"]: row for row in FIXTURES}
# The resp line's settlement policy (Odoo 9fb90ee settles exactly these).
SETTLE = {
    "plain_text",
    "plain_text_no_details",
    "text_with_signature",
    "reasoning",
    "reasoning_with_thought_summary",
    "cached_implicit",
    "cached_explicit_details",
    "cached_and_reasoning",
    "max_tokens_with_thinking",
    "max_tokens_thinking_only",
    "max_tokens_thinking_only_parts_empty",
    "citation_stop",
    "zero_image_modality",
}
# LiteLLM billed exactly, only the reply is refused: the ledger records it.
BILLED_REFUSAL = {
    "recitation": "response_choice",
    # Owner 2026-12-22: Gemini prompt-only billing (completion 0) is recorded.
    "safety_candidate": "response_choice",
    "prompt_blocked": "response_choice",
    "empty_candidates": "response_choice",
    "no_candidates_key": "response_choice",
}
# Billing itself does not verify: the hold stays pending (fail closed).
HOLD = {
    # LiteLLM prices these modality splits as separate binary64 terms, so the
    # tariff replay over the text totals already fails before the usage rule.
    "image_prompt_modality": "direct_charge",
    "candidates_audio_modality": "direct_charge",
    "tool_use_tokens": "direct_charge",
    "total_excludes_thoughts": "direct_counts",
    "thinking_only_total_excludes": "direct_counts",
}


def digest(text):
    return sha256(text.encode("ascii")).hexdigest()


def vertex_nano(metadata):
    """Independent Vertex price: uncached input, cache read, candidates and thoughts."""
    prompt = metadata.get("promptTokenCount", 0)
    cached = metadata.get("cachedContentTokenCount", 0)
    output = metadata.get("candidatesTokenCount", 0) + metadata.get("thoughtsTokenCount", 0)
    return (prompt - cached) * 1500 + cached * 150 + output * 9000


def http_reply(body, headers):
    fields = [*headers, ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
    return (
        b"HTTP/1.1 200 Fixture\r\n"
        + b"".join(f"{name}: {value}\r\n".encode("ascii") for name, value in fields)
        + b"Connection: close\r\n\r\n"
        + body
    )


def headers_for(row, **changes):
    headers = {**row["headers"], **changes}
    return [(name, value) for name, value in headers.items() if value is not None]


def key_info(models):
    return {
        "key": digest(KEY),
        "info": {
            "key_alias": client._ALIAS,
            "models": models,
            "rpm_limit": 6,
            "tpm_limit": 16384,
            "max_budget": "0.1",
            "expires": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "spend": "0",
        },
    }


class WireCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", digest(IP)))
        self.transport = client.Client(IP, KEY, client._ALIAS)

    @contextmanager
    def connection(self, raw_reply):
        sock = Mock()
        sock.makefile.return_value = BytesIO(raw_reply)
        with (
            patch.object(client.socket, "socket", return_value=sock),
            patch.object(
                client.socket, "getaddrinfo", side_effect=AssertionError("DNS forbidden")
            ),
            patch.object(client, "Timer"),
        ):
            yield sock

    def complete(self, row, body=None, request=None, **header_changes):
        raw = row["proxy_body_raw"].encode() if body is None else body
        prepared = prepare_request(request or row["request"])
        with self.connection(http_reply(raw, headers_for(row, **header_changes))) as sock:
            result = self.transport.complete(prepared)
        sent = b"".join(c.args[0] for c in sock.sendall.call_args_list)
        return result, sent

    def mutated(self, scenario, edit):
        body = json.loads(CAPTURED[scenario]["proxy_body_raw"])
        edit(body)
        return json.dumps(body).encode()


class TariffTests(unittest.TestCase):
    def test_rates_are_the_odoo_catalog_and_reserve_matches_odoo(self):
        # 930000 / 5580000 / 93000 quota per million = 59.52 / 357.12 / 5.952 points.
        self.assertEqual(price._GEMINI_RATES, (1500, 9000, 150))
        self.assertEqual(
            tuple(rate * 620 for rate in price._GEMINI_RATES), (930000, 5580000, 93000)
        )
        self.assertEqual(contract._RESERVE_RATES[GEMINI], (1500, 9000))
        prepared = prepare_request(
            {"model": GEMINI, "messages": [{"role": "user", "content": "x"}]}
        )
        self.assertEqual(prepared.max_cost_nano, 7168 * 1500 + 1024 * 9000)
        # Odoo reserves ceil(8192 * 0.93 + 1024 * (5.58 - 0.93)) = 12381 quota.
        self.assertEqual(-(-prepared.max_cost_nano * 620 // 1_000_000), 12381)
        self.assertEqual(
            prepared.payload(),
            {
                "model": GEMINI,
                "messages": [{"role": "user", "content": "x"}],
                "max_tokens": 1024,
                "stream": False,
                "num_retries": 0,
                "disable_fallbacks": True,
            },
        )

    def test_pinned_deployment_and_names(self):
        self.assertEqual(
            price.DEPLOYMENTS[GEMINI], {digest("woow-vertex-gemini-3-5-flash-01")}
        )
        self.assertEqual(price.MODEL_NAMES, {GEMINI: "vertex_ai/gemini-3.5-flash"})

    def test_input_header_is_the_uncached_part(self):
        usage = json.loads(CAPTURED["cached_implicit"]["proxy_body_raw"])["usage"]
        amounts = {
            name.removeprefix("x-litellm-response-cost"): value
            for name, value in CAPTURED["cached_implicit"]["headers"].items()
            if name.startswith("x-litellm-response-cost")
        }
        expected = 2048 * 1500 + 2048 * 150 + 30 * 9000
        self.assertEqual(price.validate_cost(GEMINI, usage, amounts), expected)
        for field, value, code in (
            # Claude's nested input (uncached + cache read) is not LiteLLM's Vertex header.
            ("-input", "0.0033792", "direct_charge"),
            ("-input", "0.0030720000000000001", "direct_charge"),
            ("", "0.0036492000000000003", "direct_charge"),
            ("-output", "0.00027000000000000006", "direct_charge"),
            ("-original", " 0.0036492", "direct_amount"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(AdapterError, f"^{code}$"):
                price.validate_cost(GEMINI, usage, {**amounts, field: value})

    def test_reasoning_is_billed_at_the_output_rate(self):
        row = CAPTURED["cached_and_reasoning"]
        usage = json.loads(row["proxy_body_raw"])["usage"]
        amounts = {
            name.removeprefix("x-litellm-response-cost"): value
            for name, value in row["headers"].items()
            if name.startswith("x-litellm-response-cost")
        }
        self.assertEqual(
            price.validate_cost(GEMINI, usage, amounts), 600 * 1500 + 400 * 150 + 300 * 9000
        )


class CapturedReplyTests(WireCase):
    def test_every_captured_reply_settles_refuses_or_holds(self):
        self.assertEqual(len(FIXTURES), 23)
        self.assertEqual(SETTLE | BILLED_REFUSAL.keys() | HOLD.keys(), CAPTURED.keys())
        for row in FIXTURES:
            name = row["scenario"]
            with self.subTest(scenario=name):
                if name in SETTLE:
                    (reply, evidence), sent = self.complete(row)
                    cost = vertex_nano(row["usage_metadata"])
                    self.assertEqual(evidence.cost_nano, cost)
                    self.assertEqual(evidence.provider, "vertex_ai")
                    self.assertEqual(evidence.model, GEMINI)
                    self.assertEqual(
                        evidence.deployment_id_sha256,
                        digest("woow-vertex-gemini-3-5-flash-01"),
                    )
                    self.assertEqual(reply["model"], GEMINI)
                    self.assertIn(b'"model":"gemini-3.5-flash"', sent)
                elif name in BILLED_REFUSAL:
                    with self.assertRaises(BilledRefusal) as refused:
                        self.complete(row)
                    self.assertEqual(str(refused.exception), BILLED_REFUSAL[name])
                    self.assertEqual(
                        refused.exception.receipt.cost_nano,
                        vertex_nano(row["usage_metadata"]),
                    )
                    self.assertEqual(refused.exception.receipt.provider, "vertex_ai")
                else:
                    with self.assertRaises(AdapterError) as held:
                        self.complete(row)
                    self.assertNotIsInstance(held.exception, BilledRefusal)
                    self.assertEqual(str(held.exception), HOLD[name])

    def test_projection_is_exactly_the_odoo_gemini_shape(self):
        (reply, _), _ = self.complete(CAPTURED["cached_and_reasoning"])
        self.assertEqual(
            reply,
            {
                "id": "offlineSyntheticResponseId01",
                "object": "chat.completion",
                "created": 1797867490,
                "model": GEMINI,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Synthetic answer."},
                        "finish_reason": "stop",
                        "provider_specific_fields": {"native_finish_reason": "STOP"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 300,
                    "total_tokens": 1300,
                    "prompt_tokens_details": {"cached_tokens": 400, "text_tokens": 600},
                    "completion_tokens_details": {"reasoning_tokens": 200, "text_tokens": 100},
                },
            },
        )
        (reply, _), _ = self.complete(CAPTURED["max_tokens_thinking_only"])
        self.assertEqual(reply["choices"][0]["message"]["content"], "")
        self.assertEqual(reply["choices"][0]["finish_reason"], "length")
        self.assertEqual(
            reply["choices"][0]["provider_specific_fields"],
            {"native_finish_reason": "MAX_TOKENS"},
        )
        self.assertEqual(
            reply["usage"]["completion_tokens_details"],
            {"reasoning_tokens": 1024, "text_tokens": 0},
        )
        (reply, _), _ = self.complete(CAPTURED["plain_text_no_details"])
        self.assertEqual(
            reply["usage"],
            {
                "prompt_tokens": 3,
                "completion_tokens": 1,
                "total_tokens": 4,
                "completion_tokens_details": {"text_tokens": 1},
            },
        )

    def test_headers_pin_group_name_and_single_deployment(self):
        row = CAPTURED["plain_text"]
        for changes, code in (
            ({"x-litellm-model-name": "anthropic/gemini-3.5-flash"}, "direct_model"),
            ({"x-litellm-model-name": None}, "direct_model"),
            ({"x-litellm-model-name": "gemini/gemini-3.5-flash"}, "direct_model"),
            ({"x-litellm-model-group": "vertex_ai/gemini-3.5-flash"}, "direct_model"),
            ({"x-litellm-model-id": "woow-vertex-gemini-3-5-flash-02"}, "direct_deployment"),
            ({"x-litellm-attempted-retries": "1"}, "live_attempts"),
            ({"x-litellm-attempted-fallbacks": "1"}, "live_attempts"),
            ({"x-litellm-response-cost-output": None}, "direct_amount"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                AdapterError, f"^{code}$"
            ):
                self.complete(row, **changes)

    def test_informational_vertex_keys_with_decimal_floats_are_dropped(self):
        def edit(body):
            body["vertex_ai_safety_results"] = [
                [{"category": "HARM_CATEGORY_HARASSMENT", "probabilityScore": 0.0123}]
            ]
            body["vertex_ai_citation_metadata"] = [{"citations": [{"startIndex": 0}]}]
            body["vertex_ai_grounding_metadata"] = None
            del body["vertex_ai_url_context_metadata"]
            body["service_tier"] = "default"

        (reply, _), _ = self.complete(
            CAPTURED["reasoning_with_thought_summary"],
            self.mutated("reasoning_with_thought_summary", edit),
        )
        self.assertEqual(
            set(reply), {"id", "object", "created", "model", "choices", "usage"}
        )
        self.assertNotIn("vertex", json.dumps(reply))
        self.assertNotIn("thought", json.dumps(reply))

    def test_reply_only_defects_record_billing_and_refuse(self):
        base = "reasoning_with_thought_summary"

        def choice(body):
            return body["choices"][0]

        def message(body):
            return body["choices"][0]["message"]

        for label, edit, code in (
            ("grounding ran", lambda b: b.update(vertex_ai_grounding_metadata=[{}]), "response_shape"),
            ("url context ran", lambda b: b.update(vertex_ai_url_context_metadata=[{}]), "response_shape"),
            ("safety not a list", lambda b: b.update(vertex_ai_safety_results={}), "response_shape"),
            ("unknown top key", lambda b: b.update(system_fingerprint="fp"), "response_shape"),
            ("priority tier", lambda b: b.update(service_tier="priority"), "response_shape"),
            ("native missing", lambda b: choice(b).pop("provider_specific_fields"), "response_choice"),
            (
                "native mismatch",
                lambda b: choice(b).update(provider_specific_fields={"native_finish_reason": "MAX_TOKENS"}),
                "response_choice",
            ),
            (
                "native unknown",
                lambda b: choice(b).update(provider_specific_fields={"native_finish_reason": "OTHER"}),
                "response_choice",
            ),
            (
                "native extra key",
                lambda b: choice(b)["provider_specific_fields"].update(extra=1),
                "response_choice",
            ),
            ("image returned", lambda b: message(b).update(images=[{"url": "x"}]), "response_message"),
            ("annotation", lambda b: message(b).update(annotations=[{"type": "url"}]), "response_message"),
            ("audio key", lambda b: message(b).update(audio=None), "response_message"),
            (
                "server tool",
                lambda b: message(b).update(
                    provider_specific_fields={"server_side_tool_invocations": [{}]}
                ),
                "response_message",
            ),
            (
                "empty signatures",
                lambda b: message(b).update(provider_specific_fields={"thought_signatures": [""]}),
                "response_message",
            ),
            (
                "tool block",
                lambda b: message(b).update(thinking_blocks=[{"type": "tool_use", "thinking": ""}]),
                "response_message",
            ),
            ("tool call", lambda b: message(b).update(tool_calls=[{"id": "x"}]), "response_message"),
        ):
            with self.subTest(label=label):
                body = self.mutated(base, edit)
                with self.assertRaises(BilledRefusal) as refused:
                    self.complete(CAPTURED[base], body)
                self.assertEqual(str(refused.exception), code)
                self.assertEqual(refused.exception.receipt.cost_nano, 40 * 1500 + 204 * 9000)

    def test_thinking_text_needs_reasoning_and_null_text_needs_all_reasoning(self):
        # Thinking text but no reasoning tokens: refused like Odoo (billing verifies).
        row = CAPTURED["text_with_signature"]

        def thoughts(body):
            body["choices"][0]["message"]["reasoning_content"] = "summary"

        with self.assertRaises(BilledRefusal) as refused:
            self.complete(row, self.mutated("text_with_signature", thoughts))
        self.assertEqual(str(refused.exception), "usage")

        # A null answer with visible tokens is not an all-thinking MAX_TOKENS reply.
        def visible(body):
            body["choices"][0]["message"]["content"] = None

        with self.assertRaises(BilledRefusal) as refused:
            self.complete(
                CAPTURED["max_tokens_with_thinking"],
                self.mutated("max_tokens_with_thinking", visible),
            )
        self.assertEqual(str(refused.exception), "response_text")

    def test_billing_relevant_unknowns_keep_the_hold(self):
        base = "reasoning"

        def usage(body):
            return body["usage"]

        for label, edit in (
            ("usage cost", lambda b: usage(b).update(cost=0.001896)),
            ("cache write", lambda b: usage(b).update(cache_creation_input_tokens=0)),
            ("unknown usage", lambda b: usage(b).update(server_tool_use={})),
            ("prompt audio", lambda b: usage(b)["prompt_tokens_details"].update(audio_tokens=1)),
            ("prompt video", lambda b: usage(b)["prompt_tokens_details"].update(video_tokens=2)),
            ("bool modality", lambda b: usage(b)["prompt_tokens_details"].update(image_tokens=False)),
            ("unknown detail", lambda b: usage(b)["prompt_tokens_details"].update(tokens=0)),
            (
                "text + reasoning != completion",
                lambda b: usage(b)["completion_tokens_details"].update(text_tokens=23),
            ),
            (
                "reasoning without text",
                lambda b: usage(b)["completion_tokens_details"].pop("text_tokens"),
            ),
            (
                "prompt text + cache != prompt",
                lambda b: usage(b)["prompt_tokens_details"].update(text_tokens=39),
            ),
            ("cache read mismatch", lambda b: usage(b).update(cache_read_input_tokens=1)),
        ):
            with self.subTest(label=label):
                with self.assertRaises(AdapterError) as held:
                    self.complete(CAPTURED[base], self.mutated(base, edit))
                self.assertNotIsInstance(held.exception, BilledRefusal)

    def test_null_modalities_are_dropped_like_odoo(self):
        def nulls(body):
            body["usage"]["prompt_tokens_details"].update(
                image_tokens=None, audio_tokens=None, video_tokens=None
            )
            body["usage"]["completion_tokens_details"].update(
                audio_tokens=None, accepted_prediction_tokens=None
            )

        (reply, evidence), _ = self.complete(
            CAPTURED["reasoning"], self.mutated("reasoning", nulls)
        )
        self.assertEqual(evidence.cost_nano, 40 * 1500 + 204 * 9000)
        self.assertEqual(
            reply["usage"]["completion_tokens_details"],
            {"reasoning_tokens": 180, "text_tokens": 24},
        )

    def test_over_the_member_limit_keeps_the_hold(self):
        row = CAPTURED["max_tokens_with_thinking"]
        request = {**row["request"], "max_tokens": 16}
        with self.assertRaises(AdapterError) as held:
            self.complete(row, request=request)
        self.assertNotIsInstance(held.exception, BilledRefusal)


class ContractDirectTests(unittest.TestCase):
    """The billing half alone, used for a refused reply."""

    def test_verify_billing_canonicalizes_vertex_usage(self):
        prepared = prepare_request(CAPTURED["cached_and_reasoning"]["request"])
        raw = json.loads(CAPTURED["cached_and_reasoning"]["proxy_body_raw"])
        cost = 600 * 1500 + 400 * 150 + 300 * 9000
        response_id, usage = verify_billing(prepared, raw, cost)
        self.assertEqual(response_id, "offlineSyntheticResponseId01")
        self.assertEqual(usage["completion_tokens_details"]["text_tokens"], 100)
        with self.assertRaisesRegex(AdapterError, "^cost$"):
            verify_billing(prepared, raw, cost + 1)
        with self.assertRaisesRegex(AdapterError, "^cost$"):
            validate_response(prepared, raw, cost - 150)

    def test_gemini_reply_never_reaches_claude_rates(self):
        raw = json.loads(CAPTURED["plain_text"]["proxy_body_raw"])
        raw["model"] = OPUS
        prepared = prepare_request({**CAPTURED["plain_text"]["request"], "model": OPUS})
        # A Vertex-shaped body under a Claude model keeps the Claude contract.
        with self.assertRaisesRegex(AdapterError, "^response_shape$"):
            validate_response(prepared, raw, 12 * 4000 + 20_000)


class KeyScopeTests(WireCase):
    def check(self, models):
        with patch.object(self.transport, "_call", return_value=(key_info(models), None)):
            return self.transport.check_key()

    def test_pair_or_trio_accepted_in_either_order_of_rollout(self):
        self.assertFalse(self.transport.serves(OPUS))
        self.assertEqual(self.check([SONNET, OPUS]), 0)
        self.assertTrue(self.transport.serves(OPUS) and self.transport.serves(SONNET))
        self.assertFalse(self.transport.serves(GEMINI))
        self.assertEqual(self.check([GEMINI, SONNET, OPUS]), 0)
        self.assertTrue(all(map(self.transport.serves, (OPUS, SONNET, GEMINI))))

    def test_other_model_lists_fail_and_clear_the_grant(self):
        self.check([OPUS, SONNET, GEMINI])
        for models in (
            [GEMINI],
            [OPUS, GEMINI],
            [OPUS, SONNET, GEMINI, GEMINI],
            [OPUS, SONNET, "gemini-3.5-pro"],
            [OPUS, SONNET, GEMINI, "vertex_ai/gemini-3.5-flash"],
            [OPUS, SONNET, "woow-vertex-gemini-3-5-flash-01"],
            [OPUS, SONNET, 1],
            ["all-proxy-models"],
            [],
        ):
            with self.subTest(models=models), self.assertRaisesRegex(
                AdapterError, "^live_key_scope$"
            ):
                self.check(models)
            self.assertFalse(self.transport.serves(OPUS))
            self.assertFalse(self.transport.serves(GEMINI))

    def test_grant_helper_fields_do_not_change_scope(self):
        # inpod_grant_key.py may add per-model limits; they are not route overrides.
        data = key_info([OPUS, SONNET, GEMINI])
        data["info"]["model_rpm_limit"] = {GEMINI: 120}
        data["info"]["model_tpm_limit"] = {GEMINI: 983040}
        with patch.object(self.transport, "_call", return_value=(data, None)):
            self.assertEqual(self.transport.check_key(), 0)


class TimeoutTests(WireCase):
    def test_gemini_paid_call_keeps_the_twenty_second_deadline(self):
        prepared = prepare_request(CAPTURED["plain_text"]["request"])
        with (
            patch.object(client, "monotonic", return_value=1000.0),
            patch.object(client, "_Connection", side_effect=TimeoutError) as connection,
            self.assertRaisesRegex(AdapterError, "^live_transport$"),
        ):
            self.transport.complete(prepared)
        self.assertEqual(connection.call_args.args, (IP, 1020.0))


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "ledger").mkdir(mode=0o700)
        self.args = (self.root / "ledger" / "budget.db", "a" * 64, 10**9, 10**9)
        self.budget = Budget.create(*self.args)
        self.gemini = prepare_request(CAPTURED["plain_text"]["request"])
        self.live = Mock(spec=client.Client)
        self.live.check_key.return_value = 0
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def evidence(self, cost=27_000):
        return client._receipt(
            self.gemini,
            "offlineSyntheticResponseId01",
            {"prompt_tokens": 12, "completion_tokens": 1},
            cost,
            digest("woow-vertex-gemini-3-5-flash-01"),
        )

    def test_pair_only_key_refuses_gemini_before_any_hold(self):
        self.live.serves.side_effect = lambda model: model != GEMINI
        for make in (service.dispatcher, service.general_dispatcher):
            with self.subTest(dispatcher=make.__name__):
                with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                    make(self.live, self.budget)("1" * 32, self.gemini)
                self.assertEqual(self.budget.report()["requests"], 0)
                self.live.complete.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "live_model_scope\n" * 2)

    def test_gemini_success_records_the_vertex_receipt(self):
        self.live.serves.return_value = True
        self.live.complete.return_value = ({"reply": 1}, self.evidence())
        self.assertEqual(
            service.dispatcher(self.live, self.budget)("1" * 32, self.gemini), {"reply": 1}
        )
        report = self.budget.report()
        self.assertEqual((report["pending"], report["cost_nano"]), (0, 27_000))

    def test_timeout_keeps_the_hold_and_freezes_until_reviewed(self):
        self.live.serves.return_value = True
        self.live.complete.side_effect = AdapterError("live_transport")
        send = service.dispatcher(self.live, self.budget)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            send("1" * 32, self.gemini)
        report = self.budget.report()
        self.assertEqual(report["pending"], 1)
        self.assertEqual(report["held_nano"], self.gemini.max_cost_nano)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            send("2" * 32, self.gemini)
        self.assertEqual(self.live.complete.call_count, 1)
        self.assertEqual(self.stderr.getvalue(), "live_transport\nlive_frozen\n")

    def test_billed_refusal_records_gemini_billing(self):
        self.live.serves.return_value = True
        self.live.complete.side_effect = BilledRefusal("response_choice", self.evidence(64_500))
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            service.dispatcher(self.live, self.budget)("1" * 32, self.gemini)
        report = self.budget.report()
        self.assertEqual((report["pending"], report["cost_nano"]), (0, 64_500))


if __name__ == "__main__":
    unittest.main()
