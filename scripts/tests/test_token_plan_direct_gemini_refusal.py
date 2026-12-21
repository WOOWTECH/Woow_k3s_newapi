"""Gemini prompt-only billing (completion 0) is recorded and refused, never a freeze.

Owner decision 2026-12-22: a Gemini reply with no output (SAFETY, a blocked prompt, no
candidates, an empty answer) that LiteLLM billed for its prompt is a BilledRefusal when
every billing check holds: pinned deployment, 0 retries and fallbacks, model headers,
and cost headers exactly equal to the prompt-only tariff (output 0). Anything else
keeps the hold. Claude is unchanged: completion must still be at least 1.
"""

import io
import json
import sys
import unittest
from contextlib import redirect_stderr
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import token_plan_direct_client as client
import token_plan_direct_price as price
import token_plan_direct_service as service
from test_token_plan_direct_gemini import (
    CAPTURED,
    GEMINI,
    OPUS,
    SONNET,
    WireCase,
    digest,
    headers_for,
    http_reply,
)
from test_token_plan_general import GENERAL_INFO, KEY, NOW, LedgerCase
from token_plan_direct_contract import (
    AdapterError,
    BilledRefusal,
    prepare_request,
    validate_response,
    verify_billing,
)

BLOCKED = ("safety_candidate", "prompt_blocked", "empty_candidates", "no_candidates_key")
GEMINI_DEPLOYMENT = digest("woow-vertex-gemini-3-5-flash-01")
CLAUDE_DEPLOYMENT = "fixture-opus-deployment"


def usd(nano):
    return float(Decimal(f"{nano}e-9"))


def prompt_only_headers(prompt, cached):
    """LiteLLM 1.104.0 Vertex headers for a reply with no output (no cache-read header)."""
    stored = (prompt - cached) * usd(1500) + cached * usd(150)
    read = cached * usd(150)
    total = str(stored + 0.0)
    return {
        "x-litellm-response-cost": total,
        "x-litellm-response-cost-original": total,
        "x-litellm-response-cost-input": str(stored - read),
        "x-litellm-response-cost-output": "0.0",
    }


def blocked_body(prompt=25, cached=0, *, response_id="chatcmpl-blocked-0001", choices=()):
    usage = {"completion_tokens": 0, "prompt_tokens": prompt, "total_tokens": prompt}
    usage["prompt_tokens_details"] = {"text_tokens": prompt - cached}
    if cached:
        usage["prompt_tokens_details"]["cached_tokens"] = cached
    return {
        "id": response_id,
        "created": 1797867490,
        "model": GEMINI,
        "object": "chat.completion",
        "choices": list(choices),
        "usage": usage,
        "vertex_ai_grounding_metadata": [],
        "vertex_ai_url_context_metadata": [],
        "vertex_ai_safety_results": [],
        "vertex_ai_citation_metadata": [],
    }


def answer(content, finish="stop", native="STOP"):
    return {
        "index": 0,
        "finish_reason": finish,
        "message": {"role": "assistant", "content": content},
        "provider_specific_fields": {"native_finish_reason": native},
    }


class BlockedCase(WireCase):
    row = CAPTURED["safety_candidate"]

    def send(self, body, prompt=25, cached=0, **header_changes):
        headers = {**prompt_only_headers(prompt, cached), **header_changes}
        return self.complete(self.row, json.dumps(body).encode(), **headers)


class CapturedBlockedReplies(BlockedCase):
    def test_captured_blocked_replies_record_the_prompt_only_charge(self):
        for name in BLOCKED:
            row = CAPTURED[name]
            with self.subTest(scenario=name):
                body = json.loads(row["proxy_body_raw"])
                self.assertEqual(body["usage"]["completion_tokens"], 0)
                with self.assertRaises(BilledRefusal) as refused:
                    self.complete(row)
                receipt = refused.exception.receipt
                self.assertEqual(str(refused.exception), "response_choice")
                self.assertEqual(receipt.cost_nano, 25 * 1500)
                self.assertEqual((receipt.input_tokens, receipt.output_tokens), (25, 0))
                self.assertEqual((receipt.model, receipt.provider), (GEMINI, "vertex_ai"))
                self.assertEqual(receipt.deployment_id_sha256, GEMINI_DEPLOYMENT)
                self.assertEqual(receipt.request_id_sha256, digest(body["id"]))
                self.assertFalse(receipt.non_billed)
                # The captured total is LiteLLM's binary64, not the exact decimal.
                self.assertEqual(row["headers"]["x-litellm-response-cost"], "3.7500000000000003e-05")

    def test_derived_headers_match_the_capture(self):
        for name in BLOCKED:
            with self.subTest(scenario=name):
                captured = CAPTURED[name]["headers"]
                for field, value in prompt_only_headers(25, 0).items():
                    self.assertEqual(captured[field], value)


class EmptyAnswers(BlockedCase):
    def test_every_zero_output_shape_is_refused_with_its_billing_recorded(self):
        for label, choices, code in (
            ("no choices", (), "response_choice"),
            ("content filter, null", ({"index": 0, "finish_reason": "content_filter",
                                       "message": {"role": "assistant", "content": None}},),
             "response_choice"),
            ("empty STOP", (answer(""),), "response_text"),
            ("blank STOP", (answer("  "),), "response_text"),
            ("null STOP", (answer(None),), "response_text"),
            ("empty MAX_TOKENS", (answer("", "length", "MAX_TOKENS"),), "usage"),
            ("null MAX_TOKENS", (answer(None, "length", "MAX_TOKENS"),), "usage"),
            # Text with no billed output is never settled: Odoo would bill it at 0.
            ("text but completion 0", (answer("Synthetic answer."),), "usage"),
        ):
            with self.subTest(label=label):
                with self.assertRaises(BilledRefusal) as refused:
                    self.send(blocked_body(choices=choices))
                self.assertEqual(str(refused.exception), code)
                self.assertEqual(refused.exception.receipt.cost_nano, 37_500)
                self.assertEqual(refused.exception.receipt.output_tokens, 0)

    def test_cached_prompt_is_billed_at_the_cache_read_rate(self):
        for prompt, cached in ((40, 16), (2048, 2048), (8192, 1), (1, 0), (3, 1)):
            with self.subTest(prompt=prompt, cached=cached):
                with self.assertRaises(BilledRefusal) as refused:
                    self.send(blocked_body(prompt, cached), prompt, cached)
                self.assertEqual(
                    refused.exception.receipt.cost_nano,
                    (prompt - cached) * 1500 + cached * 150,
                )
                self.assertEqual(refused.exception.receipt.input_tokens, prompt)

    def test_legacy_cache_read_field_is_accepted_when_consistent(self):
        body = blocked_body(40, 16)
        body["usage"]["cache_read_input_tokens"] = 16
        with self.assertRaises(BilledRefusal) as refused:
            self.send(body, 40, 16)
        self.assertEqual(refused.exception.receipt.cost_nano, 24 * 1500 + 16 * 150)

    def test_zero_completion_details_are_accepted(self):
        body = blocked_body()
        body["usage"]["completion_tokens_details"] = {
            "reasoning_tokens": 0,
            "text_tokens": 0,
            "audio_tokens": None,
            "image_tokens": 0,
        }
        with self.assertRaises(BilledRefusal) as refused:
            self.send(body)
        self.assertEqual(refused.exception.receipt.cost_nano, 37_500)


class StillFailsClosed(BlockedCase):
    def assert_held(self, code, body=None, prompt=25, cached=0, *, priced=True, **headers):
        """The wire result keeps the hold.

        A header or tariff failure (priced=False) is the wire code. Otherwise the
        reply half's code is re-raised, so check the billing half's own refusal.
        """
        body = blocked_body() if body is None else body
        with self.assertRaises(AdapterError) as held:
            self.send(body, prompt, cached, **headers)
        self.assertNotIsInstance(held.exception, BilledRefusal)
        if headers or not priced:
            self.assertEqual(str(held.exception), code)
        else:
            prepared = prepare_request(self.row["request"])
            cost = (prompt - cached) * 1500 + cached * 150
            with self.assertRaises(AdapterError) as billing:
                verify_billing(prepared, deepcopy(body), cost)
            self.assertEqual(str(billing.exception), code)

    def test_cost_headers_must_be_exactly_prompt_only(self):
        for label, headers, code in (
            ("total one ulp up", {"x-litellm-response-cost": "3.7500000000000004e-05"}, "direct_charge"),
            ("total short", {"x-litellm-response-cost": "3.6e-05"}, "direct_charge"),
            ("original differs", {"x-litellm-response-cost-original": "3.9e-05"}, "direct_charge"),
            ("output charged", {"x-litellm-response-cost-output": "9e-06"}, "direct_charge"),
            ("input differs", {"x-litellm-response-cost-input": "3.6e-05"}, "direct_charge"),
            (
                "all zero",
                dict.fromkeys(prompt_only_headers(25, 0), "0.0"),
                "direct_charge",
            ),
            ("input missing", {"x-litellm-response-cost-input": None}, "direct_amount"),
            ("not a number", {"x-litellm-response-cost": "free"}, "direct_amount"),
        ):
            with self.subTest(label=label):
                self.assert_held(code, **headers)
        # A cached prompt priced as uncached is not the prompt-only tariff.
        self.assert_held("direct_charge", blocked_body(40, 16), 40, 16,
                         **prompt_only_headers(40, 0))

    def test_route_attempts_and_names_are_still_pinned(self):
        for label, headers, code in (
            ("retry", {"x-litellm-attempted-retries": "1"}, "live_attempts"),
            ("fallback", {"x-litellm-attempted-fallbacks": "1"}, "live_attempts"),
            ("group", {"x-litellm-model-group": OPUS}, "direct_model"),
            ("name", {"x-litellm-model-name": "gemini/gemini-3.5-flash"}, "direct_model"),
            ("bare name", {"x-litellm-model-name": GEMINI}, "direct_model"),
            ("deployment", {"x-litellm-model-id": "woow-vertex-gemini-3-5-flash-02"}, "direct_deployment"),
        ):
            with self.subTest(label=label):
                self.assert_held(code, **headers)

    def test_usage_rules_still_apply(self):
        def edit(change):
            body = blocked_body()
            change(body["usage"])
            return body

        for label, body, code in (
            ("null cached", edit(lambda u: u["prompt_tokens_details"].update(cached_tokens=None)), "direct_counts"),
            ("reasoning without output", edit(lambda u: u.update(completion_tokens_details={"reasoning_tokens": 1})), "direct_counts"),
            ("visible text without output", edit(lambda u: u.update(completion_tokens_details={"text_tokens": 1})), "usage"),
            ("prompt subtotal", edit(lambda u: u["prompt_tokens_details"].update(text_tokens=24)), "usage"),
            ("total", edit(lambda u: u.update(total_tokens=26)), "usage"),
            ("usage cost", edit(lambda u: u.update(cost=3.75e-05)), "usage"),
            ("cache write", edit(lambda u: u.update(cache_creation_input_tokens=0)), "usage"),
            ("unknown usage", edit(lambda u: u.update(server_tool_use={})), "usage"),
            ("prompt image", edit(lambda u: u["prompt_tokens_details"].update(image_tokens=1)), "usage"),
            ("tool use prompt", edit(lambda u: u["prompt_tokens_details"].update(tool_use_tokens=3)), "usage"),
            ("output audio", edit(lambda u: u.update(completion_tokens_details={"audio_tokens": 1})), "usage"),
            ("negative output", edit(lambda u: u.update(completion_tokens=-1, total_tokens=24)), "direct_counts"),
            ("bool output", edit(lambda u: u.update(completion_tokens=False)), "direct_counts"),
            ("cache read mismatch", edit(lambda u: u.update(cache_read_input_tokens=1)), "direct_charge"),
        ):
            with self.subTest(label=label):
                self.assert_held(code, body, priced=not code.startswith("direct_"))

    def test_an_empty_prompt_bills_nothing_and_keeps_the_hold(self):
        body = blocked_body()
        body["usage"] = {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0}
        self.assert_held("usage", body, 0, 0)

    def test_identity_still_applies(self):
        for label, change in (
            ("model", {"model": "gemini-2.5-flash"}),
            ("object", {"object": "chat.completion.chunk"}),
            ("empty id", {"id": ""}),
            ("bad id", {"id": "-bad id"}),
            ("created", {"created": "now"}),
        ):
            with self.subTest(label=label):
                self.assert_held("response_identity", {**blocked_body(), **change})

    def test_over_the_member_limit_or_reserve_keeps_the_hold(self):
        # The prompt-only cost never exceeds a reserve, but a bad cost argument is refused.
        prepared = prepare_request(self.row["request"])
        raw = blocked_body()
        with self.assertRaisesRegex(AdapterError, "^cost$"):
            verify_billing(prepared, raw, prepared.max_cost_nano + 1)
        with self.assertRaisesRegex(AdapterError, "^cost$"):
            verify_billing(prepared, raw, 37_501)
        with self.assertRaisesRegex(AdapterError, "^cost$"):
            verify_billing(prepared, raw, 0)


class ContractHalves(unittest.TestCase):
    def test_gemini_billing_half_verifies_prompt_only(self):
        prepared = prepare_request(CAPTURED["safety_candidate"]["request"])
        response_id, usage = verify_billing(prepared, blocked_body(40, 16), 38_400)
        self.assertEqual(response_id, "chatcmpl-blocked-0001")
        self.assertEqual(
            usage,
            {
                "prompt_tokens": 40,
                "completion_tokens": 0,
                "total_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 16, "text_tokens": 24},
            },
        )

    def test_zero_output_is_never_a_settled_reply(self):
        prepared = prepare_request(CAPTURED["safety_candidate"]["request"])
        for choices in ((), (answer("x"),), (answer("", "length", "MAX_TOKENS"),)):
            with self.subTest(choices=choices), self.assertRaises(AdapterError):
                validate_response(prepared, blocked_body(choices=choices), 37_500)

    def test_claude_still_requires_output(self):
        for model, cost in ((OPUS, 2 * 4000 + 200), (SONNET, 0)):
            raw = {
                "id": "chatcmpl-claude-0",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": ""}}
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 0,
                    "total_tokens": 3,
                    "prompt_tokens_details": {"cached_tokens": 1},
                },
            }
            prepared = prepare_request(
                {"model": model, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
            )
            with self.subTest(model=model):
                with self.assertRaisesRegex(AdapterError, "^usage$"):
                    verify_billing(prepared, raw, cost)
                with self.assertRaises(AdapterError):
                    validate_response(prepared, raw, cost)


class ClaudeWireUnchanged(WireCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.object(
                client,
                "DEPLOYMENTS",
                {**price.DEPLOYMENTS, OPUS: {digest(CLAUDE_DEPLOYMENT)}},
            )
        )

    def test_claude_zero_output_keeps_the_hold(self):
        raw = {
            "id": "chatcmpl-claude-0",
            "object": "chat.completion",
            "created": 1,
            "model": OPUS,
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": ""}}
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 0,
                "total_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 1},
            },
        }
        headers = [
            ("x-litellm-model-group", OPUS),
            ("x-litellm-model-name", "anthropic/claude-opus-5-5"),
            ("x-litellm-model-id", CLAUDE_DEPLOYMENT),
            ("x-litellm-attempted-retries", "0"),
            ("x-litellm-attempted-fallbacks", "0"),
            ("x-litellm-response-cost", "0.0000082"),
            ("x-litellm-response-cost-original", "0.0000082"),
            ("x-litellm-response-cost-input", "0.0000082"),
            ("x-litellm-response-cost-output", "0"),
        ]
        prepared = prepare_request(
            {"model": OPUS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
        )
        self.assertEqual(
            price.validate_cost(OPUS, raw["usage"], {
                name.removeprefix("x-litellm-response-cost"): value
                for name, value in headers if name.startswith("x-litellm-response-cost")
            }),
            8_200,
        )
        with self.connection(http_reply(json.dumps(raw).encode(), headers)):
            with self.assertRaises(AdapterError) as held:
                self.transport.complete(prepared)
        self.assertNotIsInstance(held.exception, BilledRefusal)
        self.assertEqual(str(held.exception), "response_text")


def claude_reply(n):
    body = {
        "id": f"chatcmpl-fixture-claude-{n}",
        "object": "chat.completion",
        "created": 1,
        "model": OPUS,
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "測試"}}
        ],
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 5,
            "total_tokens": 8,
            "prompt_tokens_details": {"cached_tokens": 1},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
    }
    headers = [
        ("x-litellm-model-group", OPUS),
        ("x-litellm-model-name", "anthropic/claude-opus-5-5"),
        ("x-litellm-model-id", CLAUDE_DEPLOYMENT),
        ("x-litellm-attempted-retries", "0"),
        ("x-litellm-attempted-fallbacks", "0"),
        ("x-litellm-response-cost", "0.00010820000000000001"),
        ("x-litellm-response-cost-original", "0.00010820000000000001"),
        ("x-litellm-response-cost-input", "0.0000082"),
        ("x-litellm-response-cost-output", "0.00010000000000000002"),
    ]
    return json.dumps(body, ensure_ascii=False).encode(), headers


class GeneralServingContinues(LedgerCase):
    """The production general profile: one shared ledger, a real GeneralClient.

    LiteLLM's key counter is simulated as the binary64 sum of every billed total
    header (including the blocked prompt), so the dispatcher's counter check is real.
    """

    def setUp(self):
        super().setUp()
        self.settle_tier()
        self.change()
        self.budget = self.general()
        self.enterContext(
            patch.object(
                client,
                "DEPLOYMENTS",
                {**price.DEPLOYMENTS, OPUS: {digest(CLAUDE_DEPLOYMENT)}},
            )
        )
        close = int(NOW.timestamp())
        self.live = client.GeneralClient("10.43.0.18", KEY, close)
        self.counter = 0.000168  # the settled tier request
        self.replies = []
        real_call = client.Client._call

        def call(transport, body=None, model=None):
            if body is None:
                info = dict(
                    GENERAL_INFO,
                    models=[OPUS, SONNET, GEMINI],
                    spend=str(self.counter),
                    expires=(NOW + timedelta(days=92)).isoformat(),
                )
                return {"key": self.digest, "info": info}, None
            return real_call(transport, body, model)

        def connect(*_args, **_kwargs):
            raw, total = self.replies.pop(0)
            self.counter += float(total)  # LiteLLM posts what it billed
            sock = Mock()
            sock.makefile.return_value = BytesIO(raw)
            return sock

        self.enterContext(patch.object(client.GeneralClient, "_call", call))
        self.enterContext(patch.object(client.socket, "socket", side_effect=connect))
        self.enterContext(patch.object(client, "Timer"))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.send = service.general_dispatcher(self.live, self.budget)

    def queue_gemini(self, scenario, response_id=None):
        row = CAPTURED[scenario]
        body = json.loads(row["proxy_body_raw"])
        if response_id is not None:
            body["id"] = response_id
        raw = http_reply(json.dumps(body).encode(), headers_for(row))
        self.replies.append((raw, row["headers"]["x-litellm-response-cost"]))
        return prepare_request(row["request"])

    def queue_claude(self, n):
        body, headers = claude_reply(n)
        self.replies.append((http_reply(body, headers), "0.00010820000000000001"))
        return prepare_request(
            {"model": OPUS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
        )

    def test_blocked_replies_do_not_stop_claude_or_gemini(self):
        steps = [
            ("gemini", "plain_text", "gemini-ok-a", "ok", 12 * 1500 + 1 * 9000),
            ("gemini", "safety_candidate", "chatcmpl-blocked-a", "refused", 37_500),
            ("claude", 1, None, "ok", 108_200),
            ("gemini", "prompt_blocked", "chatcmpl-blocked-b", "refused", 37_500),
            ("gemini", "empty_candidates", "blocked-c", "refused", 37_500),
            ("gemini", "cached_and_reasoning", "gemini-ok-b", "ok", 600 * 1500 + 400 * 150 + 300 * 9000),
            ("claude", 2, None, "ok", 108_200),
            ("gemini", "no_candidates_key", "blocked-d", "refused", 37_500),
            ("claude", 3, None, "ok", 108_200),
        ]
        expected_total = 168_000
        for n, (kind, which, response_id, outcome, cost) in enumerate(steps):
            with self.subTest(step=n, kind=kind, which=which):
                if kind == "gemini":
                    prepared = self.queue_gemini(which, response_id)
                else:
                    prepared = self.queue_claude(which)
                if outcome == "ok":
                    reply = self.send(f"step-{n}", prepared)
                    self.assertEqual(reply["model"], prepared.model)
                else:
                    with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                        self.send(f"step-{n}", prepared)
                expected_total += cost
                report = self.budget.report()
                self.assertEqual(report["pending"], 0)
                self.assertEqual(report["cost_nano"], expected_total)
        self.assertEqual(self.replies, [])
        self.assertEqual(self.stderr.getvalue(), "response_choice\n" * 4)
        report = self.budget.report()
        self.assertEqual((report["requests"], report["verified"]), (10, 10))
        # Ledger = every LiteLLM total header, within the counter's binary64 rounding.
        self.assertLess(abs(Decimal(str(self.counter)) * 10**9 - report["cost_nano"]), 1)
        tail = self.budget.tail()["rows"]
        blocked = [row for row in tail if row["output_tokens"] == 0]
        self.assertEqual(len(blocked), 4)
        for row in blocked:
            self.assertEqual(
                (row["model"], row["provider"], row["deployment_digest"], row["input_tokens"],
                 row["cost_nano"]),
                (GEMINI, "vertex_ai", GEMINI_DEPLOYMENT, 25, 37_500),
            )
        self.assertEqual(
            {row["response_digest"] for row in blocked},
            {digest(i) for i in ("chatcmpl-blocked-a", "chatcmpl-blocked-b", "blocked-c", "blocked-d")},
        )

    def test_replayed_blocked_id_keeps_its_hold(self):
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("first", self.queue_gemini("safety_candidate", "chatcmpl-same"))
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("second", self.queue_gemini("prompt_blocked", "chatcmpl-same"))
        report = self.budget.report()
        self.assertEqual(report["pending"], 1)
        self.assertEqual(self.stderr.getvalue(), "response_choice\nunavailable\n")


if __name__ == "__main__":
    unittest.main()
