"""Offline, never contact the provider. Test the bound sequence and failure receipts."""

import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_probe as p


def fixtures():
    return json.loads(
        (Path(__file__).with_name("token_plan_provider.json")).read_text(),
        parse_float=D,
    )


def model_data(model):
    slug, provider, x, y, z = p.PINS[model]
    row = {
        "tag": slug,
        "model_id": model,
        "provider_name": provider,
        "context_length": 65536,
        "max_completion_tokens": 4096,
        "supported_parameters": ["max_tokens", "reasoning"],
        "service_tier": None,
        "status": 0,
        "pricing": {
            "prompt": str(D(x) / 1_000_000),
            "completion": str(D(y) / 1_000_000),
            "input_cache_read": str(D(z) / 1_000_000),
        },
    }
    return {"endpoints": [row]}


class Fake:
    def __init__(self, mode="ok"):
        self.mode = mode
        self.calls = []
        self.used = D(0)

    def matches_key_label(self, label):
        return self.mode != "not_bound"

    def key_info(self):
        data = fixtures()["key"]["data"]
        data.update(usage=self.used, limit_remaining=D(".03") - self.used)
        if self.mode == "unlimited":
            data["limit"] = None
        if self.mode == "renew":
            data["limit_reset"] = "monthly"
        return data

    def endpoint_data(self, m):
        val = model_data(m)
        if self.mode == "rate":
            val["endpoints"][0]["pricing"]["completion"] = "0.01"
        if self.mode == "ambiguous":
            val["endpoints"].append(
                dict(val["endpoints"][0], tag=p.PINS[m][0] + "/fast")
            )
        return val

    def chat(self, request):
        model = request["model"]
        slug, provider, inp, out, cache = p.PINS[model]
        assert request["provider"]["only"] == request["provider"]["order"] == [slug]
        assert (
            not request["provider"]["allow_fallbacks"]
            and request["max_tokens"] == (8 if model == p.MODELS[0] else 256)
            and request["stream"] is False
        )
        assert request["messages"] == [{"role": "user", "content": "Reply OK."}]
        assert request["reasoning"] == (
            {"enabled": False}
            if model == p.MODELS[0]
            else {"effort": "low", "exclude": True}
        )
        assert all(
            isinstance(v, str) for v in request["provider"]["max_price"].values()
        )
        self.calls.append(model)
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "decline":
            raise p.PolicyError("declined")
        raw = fixtures()["chat"]
        self.cost = (9 * D(inp) + 2 * D(out) + 3 * D(cache)) / 1_000_000
        self.used += self.cost if self.mode != "drift" else 2 * self.cost
        raw["usage"]["cost"] = self.cost
        raw["usage"]["prompt_tokens_details"]["cache_write_tokens"] = int(
            self.mode == "cache_write"
        )
        raw.update(
            model=model,
            provider=provider,
            id="gen-demo-" + str(len(self.calls)),
            created=1700000000,
        )
        if self.mode == "alias":
            raw["model"] = "wrong-alias"
        if self.mode == "duplicate":
            raw["id"] = "gen-demo-1"
        if self.mode == "short":
            raw["choices"][0]["finish_reason"] = "length"
        if self.mode == "unknown":
            raw["usage"]["unknown_cost"] = 5
        if self.mode == "tools":
            raw["choices"][0]["message"]["tool_calls"] = [1]
        if self.mode == "overcharge":
            raw["usage"]["cost"] = self.cost * 2
        return raw

    def generation(self, ref):
        item = fixtures()["generation"]["data"]
        model = self.calls[-1]
        item.update(
            id=ref, model=model, provider_name=p.PINS[model][1], total_cost=self.cost
        )
        if self.mode == "wrong_cost":
            item["total_cost"] *= 2
        if self.mode == "provider":
            item["provider_name"] = "Other"
        if self.mode.startswith("attempt_"):
            proof = {
                "status": 200,
                "provider_name": item["provider_name"],
                "is_byok": False,
                "model_permaslug": model,
                "endpoint_id": "ep_abc",
            }
            proof.update(
                {
                    "attempt_failed": {"status": 502},
                    "attempt_wrong": {"provider_name": "Other"},
                    "attempt_byok": {"is_byok": True},
                    "attempt_alias": {"model_permaslug": "other"},
                }[self.mode]
            )
            item["provider_responses"] = [proof]
        if self.mode == "twice":
            item["provider_responses"] = [{}, {}]
        return item


class Sequence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-receipts-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.client = Fake()
        self.sleep = Mock()
        self.enterContext(
            patch("socket.create_connection", side_effect=AssertionError("socket"))
        )

    def go(self, i=0, who="a" * 64):
        return p.stage(
            self.client,
            i,
            self.path,
            who,
            clock=self.sleep,
            claim=lambda index, binding: None,
        )

    def test_reasoning_parameter_must_be_advertised(self):
        row = model_data(p.MODELS[2])
        row["endpoints"][0]["supported_parameters"] = ["max_tokens"]
        with self.assertRaisesRegex(p.PolicyError, "endpoint_unsupported"):
            p.endpoint(p.MODELS[2], row)

    def test_native_usage_if_normalized_count_differs(self):
        self.go()
        self.go(1)
        chat, gen = self.client.chat, self.client.generation

        def cached(request):
            raw = chat(request)
            self.client.used -= self.client.cost
            self.client.cost = D("0.00003318")
            self.client.used += self.client.cost
            raw["usage"].update(
                prompt_tokens=201,
                completion_tokens=3,
                total_tokens=204,
                prompt_tokens_details={"cached_tokens": 128, "cache_write_tokens": 0},
                completion_tokens_details={"reasoning_tokens": 0},
                cost=self.client.cost,
            )
            return raw

        def usage(ref):
            return dict(
                gen(ref),
                tokens_prompt=3,
                tokens_completion=1,
                native_tokens_prompt=201,
                native_tokens_completion=3,
                native_tokens_cached=128,
            )

        with (
            patch.object(self.client, "chat", cached),
            patch.object(self.client, "generation", usage),
        ):
            evidence = self.go(2)
        self.assertEqual(evidence["receipt"]["cost"], "0.00003318")
        self.assertEqual(len(self.client.calls), 3)

    def test_unexpected_generation_has_safe_evidence_only(self):
        gen = self.client.generation

        def different(ref):
            return dict(
                gen(ref),
                streamed=True,
                model="untrusted sample",
                tokens_prompt=3,
                tokens_completion=1,
            )

        with (
            patch.object(self.client, "generation", different),
            self.assertRaises(p.PolicyError),
        ):
            self.go()
        self.assertFalse((self.path / "receipt-0.json").exists())
        text = (self.path / "check-0.json").read_text()
        data = json.loads(text)
        self.assertEqual(data["model_match"], "other")
        self.assertTrue(data["streamed"])
        self.assertTrue(data["id_matches"])
        self.assertFalse(data["normalized_equals_chat"])
        self.assertTrue(data["native_equals_chat"])
        self.assertNotIn("untrusted sample", text)
        self.assertNotIn("gen-demo-", text)
        self.assertEqual(len(self.client.calls), 1)

    def test_completed_json_and_streamed_generation_are_separate(self):
        gen, read = self.client.generation, self.client.key_info
        first = read()

        def delayed():
            return first if balance.call_count <= 2 else read()

        with (
            patch.object(self.client, "key_info", side_effect=delayed) as balance,
            patch.object(
                self.client, "generation", lambda ref: dict(gen(ref), streamed=True)
            ),
            self.assertRaisesRegex(p.PolicyError, "^generation_finish$"),
        ):
            self.go()
        data = json.loads((self.path / "check-0.json").read_text())
        self.assertTrue(data["streamed"])
        self.assertTrue(data["stopped"])
        self.assertTrue(data["not_cancelled"])
        self.assertFalse(data["stream_requested"])
        self.assertTrue(data["complete_chat"])
        self.assertEqual(data["answer"], "exact")
        self.assertEqual(data["audit_failure"], "generation_finish")
        spent = json.loads((self.path / "balance-0.json").read_text())
        self.assertTrue(spent["balance_matches"])
        self.assertEqual(D(spent["delta_usd"]), self.client.cost)
        self.assertEqual(balance.call_count, 3)
        self.assertFalse((self.path / "receipt-0.json").exists())
        with self.assertRaises(p.PolicyError):
            self.go()
        with self.assertRaises(FileNotFoundError):
            self.go(1)
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_missing_stream_field_or_cancelled_keeps_review_even_with_spend(self):
        for mode in ("missing", "string", "cancelled", "length"):
            with self.subTest(mode=mode):
                self.client = Fake()
                self.path = Path(self.tmp.name) / mode
                self.path.mkdir()
                gen = self.client.generation

                def inconsistent(ref, gen=gen, mode=mode):
                    data = gen(ref)
                    if mode == "missing":
                        del data["streamed"]
                    elif mode == "string":
                        data["streamed"] = "false"
                    elif mode == "length":
                        data["finish_reason"] = "length"
                    else:
                        data["cancelled"] = True
                    return data

                with (
                    patch.object(self.client, "generation", inconsistent),
                    self.assertRaisesRegex(p.PolicyError, "^generation_finish$"),
                ):
                    self.go()
                data = json.loads((self.path / "check-0.json").read_text())
                self.assertEqual(data["not_cancelled"], mode != "cancelled")
                self.assertEqual(data["stopped"], mode != "length")
                spent = json.loads((self.path / "balance-0.json").read_text())
                self.assertTrue(spent["balance_matches"])
                self.assertFalse((self.path / "receipt-0.json").exists())

    def test_review_preserves_primary_error_and_sanitizes_untrusted_text(self):
        gen, chat, read = self.client.generation, self.client.chat, self.client.key_info

        def wrong(request):
            data = chat(request)
            data["choices"][0]["message"]["content"] = "never persist this"
            return data

        def broken():
            if self.client.calls:
                raise p.Refused("transport")
            return read()

        with (
            patch.object(
                self.client, "generation", lambda ref: dict(gen(ref), cancelled=True)
            ),
            patch.object(self.client, "chat", wrong),
            patch.object(self.client, "key_info", broken),
            self.assertRaisesRegex(p.PolicyError, "^generation_finish$"),
        ):
            self.go()
        data = json.loads((self.path / "check-0.json").read_text())
        spent = json.loads((self.path / "balance-0.json").read_text())
        self.assertIsNone(spent["balance_matches"])
        self.assertNotIn("delta_usd", spent)
        self.assertEqual(spent["balance_failure"], "transport")
        self.assertEqual(data["answer"], "other")
        for path in self.path.iterdir():
            self.assertNotRegex(path.read_text(), "never persist|gen-demo-|Reply OK")
        self.assertEqual(len(self.client.calls), 1)

    def test_format_hints_never_approve_a_different_answer(self):
        for answer, category in (
            ("OK\n", "whitespace"),
            ("OK.", "punctuation"),
            ("ok", "case"),
            ("OK. details", "other"),
            ("ＯＫ", "other"),
        ):
            self.assertEqual(p.answer_class(answer), category)
        chat = self.client.chat

        def punctuated(request):
            data = chat(request)
            data["choices"][0]["message"]["content"] = "OK."
            return data

        with (
            patch.object(self.client, "chat", punctuated),
            self.assertRaisesRegex(p.PolicyError, "^unexpected_answer$"),
        ):
            self.go()
        data = json.loads((self.path / "check-0.json").read_text())
        self.assertEqual(data["answer"], "punctuation")
        self.assertTrue(
            json.loads((self.path / "balance-0.json").read_text())["balance_matches"]
        )
        self.assertFalse((self.path / "receipt-0.json").exists())

    def test_old_receipt_policy_or_missing_checks_do_not_authorize_spend(self):
        self.go()
        receipt = self.path / "receipt-0.json"
        old = json.loads(receipt.read_text())
        original = receipt.read_text()
        old.pop("policy_version", None)
        receipt.write_text(json.dumps(old))
        with self.assertRaises(p.PolicyError):
            self.go(1)
        receipt.write_text(original)
        for name in ("check-0.json", "balance-0.json"):
            path = self.path / name
            saved = path.read_text()
            path.write_text("{}")
            with self.assertRaises(p.PolicyError):
                self.go(1)
            path.write_text(saved)
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_two_attempts_are_durable_before_balance_query(self):
        self.client.mode = "twice"
        read = self.client.key_info

        def inspect():
            if self.client.calls:
                data = json.loads((self.path / "check-0.json").read_text())
                self.assertEqual(data["attempt_count"], 2)
                self.assertEqual(data["audit_failure"], "generation_attempts")
                self.assertFalse((self.path / "balance-0.json").exists())
            return read()

        with (
            patch.object(self.client, "key_info", inspect),
            self.assertRaisesRegex(p.PolicyError, "^generation_attempts$"),
        ):
            self.go()
        self.assertFalse((self.path / "receipt-0.json").exists())

    def test_two_runners_cannot_both_dispatch_the_same_probe(self):
        from types import SimpleNamespace

        first = self.path / "a"
        second = self.path / "b"
        for folder in (first, second):
            folder.mkdir()

        def acquire(index, binding):
            return p.cluster_claim(index, binding)

        with patch.object(
            p.subprocess,
            "run",
            side_effect=[SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)],
        ) as kubectl:
            p.stage(
                self.client, 0, first, "a" * 64, clock=lambda t: None, claim=acquire
            )
            winner = kubectl.call_args
            loser = Fake()
            with self.assertRaises(p.PolicyError):
                p.stage(loser, 0, second, "a" * 64, clock=lambda t: None, claim=acquire)
            self.assertFalse(loser.calls)
            self.assertEqual(winner, kubectl.call_args)
            marker = json.loads(winner.kwargs["input"])
            self.assertEqual(marker["kind"], "ConfigMap")
            self.assertTrue(marker["immutable"])
            self.assertNotIn("data", marker)
            self.assertEqual(marker["metadata"]["namespace"], "paas-stg-system")
            self.assertNotIn("sk-", str(winner))

    def test_happy_and_no_raw_output(self):
        result = [self.go(i) for i in range(3)]
        self.assertEqual(self.client.calls, list(p.MODELS))
        self.assertEqual(
            [x["receipt"]["cost"] for x in result],
            ["0.000001464", "0.00000244", "0.00000528"],
        )
        self.assertTrue(
            all(x["client_posts"] == 1 and not x["customer_charge"] for x in result)
        )
        for f in self.path.iterdir():
            self.assertNotRegex(
                f.read_text(), "gen-demo-|sk-or-|Reply OK|content|messages"
            )
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_missing_previous(self):
        for n in (1, 2):
            with self.assertRaises((FileNotFoundError, p.PolicyError)):
                self.go(n)
        self.assertFalse(self.client.calls)

    def test_broken_chain_stops_before_minimax(self):
        self.go()
        self.go(1)
        for name in ("receipt-0.json", "attempt-0.json", "receipt-1.json"):
            with self.subTest(name=name):
                target = self.path / name
                original = target.read_text()
                target.write_text(original.replace("a" * 64, "b" * 64))
                with self.assertRaises(p.PolicyError):
                    self.go(2)
                self.assertEqual(self.client.calls, list(p.MODELS[:2]))
                target.write_text(original)

    def test_later_route_drift_blocks_first_chat(self):
        routes = self.client.endpoint_data

        def changed(model):
            data = routes(model)
            if model == p.MODELS[1]:
                data["endpoints"] = []
            return data

        with (
            patch.object(self.client, "endpoint_data", side_effect=changed),
            self.assertRaises(p.PolicyError),
        ):
            self.go()
        self.assertFalse(self.client.calls)

    def test_no_renewal_or_unlimited(self):
        for mode in ("renew", "unlimited", "rate", "ambiguous", "not_bound"):
            self.client.mode = mode
            with self.assertRaises(p.PolicyError):
                self.go()
        self.assertFalse(self.client.calls)

    def test_binding(self):
        self.go()
        with self.assertRaises(p.PolicyError):
            self.go(1, "b" * 64)
        self.assertEqual(len(self.client.calls), 1)

    def test_duplicate_reference(self):
        self.go()
        self.client.mode = "duplicate"
        with self.assertRaises(p.PolicyError):
            self.go(1)
        self.assertEqual(len(self.client.calls), 2)

    def test_single_writer(self):
        def attempt(_):
            try:
                self.go()
                return 1
            except (p.PolicyError, FileExistsError):
                return 0

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(attempt, range(12))), 1)
        self.assertEqual(len(self.client.calls), 1)

    def test_generation_404_then_success_and_stale_balance_then_success(self):
        generation = self.client.generation
        snapshots = self.client.key_info
        fresh = snapshots()

        def lagging_generation(ref):
            if poll.call_count <= 2:
                raise p.Refused("http_status", status=404)
            return generation(ref)

        def lagging_balance():
            return fresh if balance.call_count <= 3 else snapshots()

        with (
            patch.object(
                self.client, "generation", side_effect=lagging_generation
            ) as poll,
            patch.object(
                self.client, "key_info", side_effect=lagging_balance
            ) as balance,
        ):
            event = self.go()
        self.assertTrue(event["ok"])
        self.assertEqual(poll.call_args_list, [call("gen-demo-1")] * 3)
        self.assertEqual(balance.call_count, 4)
        self.assertEqual(
            self.sleep.call_args_list, [call(3), call(1), call(2), call(1), call(2)]
        )
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_generation_wait_exhausts_without_another_post(self):
        with (
            patch.object(
                self.client,
                "generation",
                side_effect=p.Refused("http_status", status=404),
            ) as poll,
            self.assertRaisesRegex(p.Refused, "^http_status$") as caught,
        ):
            self.go()
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(poll.call_args_list, [call("gen-demo-1")] * 4)
        self.assertEqual(
            self.sleep.call_args_list, [call(3), call(1), call(2), call(4)]
        )
        self.assertEqual(self.client.calls, [p.MODELS[0]])
        self.assertFalse((self.path / "receipt-0.json").exists())
        with self.assertRaisesRegex(p.PolicyError, "^attempt_already_exists$"):
            self.go()
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_non_404_and_transport_failure_do_not_poll(self):
        errors = (
            p.Refused("http_status", status=403),
            p.Refused("http_status", status=429),
            p.Refused("http_status", status=503),
            p.Refused("http_status"),
            p.Refused("transport"),
        )
        for index, error in enumerate(errors):
            with self.subTest(index=index):
                self.client = Fake()
                self.path = Path(self.tmp.name) / str(index)
                self.path.mkdir()
                self.sleep.reset_mock()
                with (
                    patch.object(self.client, "generation", side_effect=error) as poll,
                    self.assertRaises(p.Refused) as caught,
                ):
                    self.go()
                self.assertIs(caught.exception, error)
                poll.assert_called_once_with("gen-demo-1")
                self.sleep.assert_called_once_with(3)
                self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_balance_only_polls_original_snapshot_and_exhausts(self):
        fresh = self.client.key_info()
        with (
            patch.object(self.client, "key_info", return_value=fresh) as balance,
            self.assertRaisesRegex(p.PolicyError, "^unreconciled_cost$"),
        ):
            self.go()
        self.assertEqual(balance.call_count, 5)
        self.assertEqual(
            self.sleep.call_args_list, [call(3), call(1), call(2), call(4)]
        )
        self.assertFalse((self.path / "receipt-0.json").exists())
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_balance_unexpected_usage_does_not_poll(self):
        self.client.mode = "drift"
        read = self.client.key_info
        with (
            patch.object(self.client, "key_info", side_effect=read) as balance,
            self.assertRaisesRegex(p.PolicyError, "^unreconciled_cost$"),
        ):
            self.go()
        self.assertEqual(balance.call_count, 2)
        self.sleep.assert_called_once_with(3)
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_balance_tail_allowance_does_not_round_reported_spend(self):
        read = self.client.key_info

        def overcharged():
            data = read()
            if self.client.calls:
                data["usage"] = D("0.0000014640000000000000000000001")
                data["limit_remaining"] = D("0.029998536")
            return data

        with (
            patch.object(self.client, "key_info", side_effect=overcharged) as balance,
            self.assertRaises(p.PolicyError),
        ):
            self.go()
        self.assertEqual(balance.call_count, 2)
        self.sleep.assert_called_once_with(3)
        self.assertEqual(self.client.calls, [p.MODELS[0]])

    def test_balance_only_allows_exact_or_bounded_subtraction_tail(self):
        data = self.client.key_info()
        used = D("0.00000179")
        for remaining in (D("0.02999821"), D("0.029998209999999997")):
            snapshot = dict(data, usage=used, limit_remaining=remaining)
            with (
                self.subTest(remaining=remaining),
                patch.object(self.client, "key_info", return_value=snapshot),
            ):
                self.assertEqual(p.key_status(self.client, False), (used, remaining))
        for remaining in (D("0.029998210000000003"), D("0.029998209999999980")):
            snapshot = dict(data, usage=used, limit_remaining=remaining)
            with (
                self.subTest(remaining=remaining),
                patch.object(self.client, "key_info", return_value=snapshot),
                self.assertRaisesRegex(p.PolicyError, "^key_usage_drift$"),
            ):
                p.key_status(self.client, False)

    def test_failures_no_automatic_retry(self):
        for mode in (
            "drift",
            "timeout",
            "decline",
            "alias",
            "unknown",
            "cache_write",
            "short",
            "tools",
            "overcharge",
            "wrong_cost",
            "twice",
            "attempt_failed",
            "attempt_wrong",
            "attempt_byok",
            "attempt_alias",
            "provider",
        ):
            with self.subTest(mode=mode):
                self.client = Fake(mode)
                self.path = Path(self.tmp.name) / mode
                self.path.mkdir()
                with self.assertRaises((TimeoutError, p.PolicyError)):
                    self.go()
                with self.assertRaises(p.PolicyError):
                    self.go()
                self.assertEqual(self.client.calls, [p.MODELS[0]])
                self.assertFalse((self.path / "receipt-0.json").exists())
                if mode == "alias":
                    self.assertTrue((self.path / "response-0.json").exists())

    def test_paid_requires_verified_preflight_for_this_identity(self):
        for uid in (None, "b" * 64, "a" * 64):
            if uid:
                (self.path / "preflight.json").write_text(
                    json.dumps({"binding": uid, "utc": "2025-01-01T00:00:00+00:00"})
                )
            with (
                patch.object(p, "STATE", self.path),
                patch.object(p.sys, "argv", ["cli", "--paid-pair"]),
                patch.object(p, "binding", return_value=("offline", "a" * 64)),
                patch.object(p, "OpenRouter", return_value=self.client),
                patch.object(p, "stage") as send,
                self.assertRaises((p.PolicyError, FileNotFoundError)),
            ):
                p.main()
            send.assert_not_called()

    def test_operator_confirmation_and_masked_label(self):
        import base64
        from types import SimpleNamespace

        key = "sk-or-v1-" + "mk0" + "x" * 40 + "abc"

        def encode(value):
            return base64.b64encode(value.encode()).decode()

        def result(checked):
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "\n".join(
                        [
                            "a1234567-1111-1111-1111-abcdabcdabcd",
                            "token-plan-stg",
                            "true",
                            encode(checked),
                            encode(key),
                        ]
                    )
                ).encode(),
            )

        with (
            patch.object(p.subprocess, "run", return_value=result("wrong")),
            self.assertRaises(p.PolicyError),
        ):
            p.binding()
        with patch.object(
            p.subprocess, "run", return_value=result("fresh-capped-no-byok-v1")
        ):
            token, identity = p.binding()
        self.assertEqual(token, key)
        self.assertEqual(len(identity), 64)
        self.assertTrue(
            p.OpenRouter(key).matches_key_label(fixtures()["key"]["data"]["label"])
        )
        self.assertFalse(p.OpenRouter(key).matches_key_label("sk-or-v1-mk0...xyz"))

    def test_preflight_is_repeatable_and_offline_with_doubles(self):
        with (
            patch.object(p, "STATE", self.path),
            patch.object(p.sys, "argv", ["cli", "--preflight"]),
            patch.object(p, "binding", return_value=("offline", "a" * 64)),
            patch.object(p, "OpenRouter", return_value=self.client),
            patch("builtins.print"),
        ):
            p.main()
            p.main()
            self.assertFalse(self.client.calls)
            self.assertEqual(
                json.loads((self.path / "preflight.json").read_text())["binding"],
                "a" * 64,
            )

    def test_binding_rejects_other_purpose_mutable_and_missing(self):
        from types import SimpleNamespace

        for purpose, immutable, rc in [
            ("wrong", "true", 0),
            ("token-plan-stg", "false", 0),
            ("token-plan-stg", "true", 1),
        ]:
            stub = SimpleNamespace(
                stdout=(
                    "-" * 36 + "\n" + purpose + "\n" + immutable + "\ninvalid\n"
                ).encode(),
                returncode=rc,
            )
            with (
                patch.object(p.subprocess, "run", return_value=stub),
                self.assertRaises(p.PolicyError),
            ):
                p.binding()


if __name__ == "__main__":
    unittest.main()
