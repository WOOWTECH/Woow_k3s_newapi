"""Offline, never contact the provider. Test the bound sequence and failure receipts."""

import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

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
        "supported_parameters": ["max_tokens"],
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
            and request["max_tokens"] == 8
            and request["stream"] is False
        )
        assert request["messages"] == [{"role": "user", "content": "Reply OK."}]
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

    def go(self, i=0, who="a" * 64):
        return p.stage(
            self.client,
            i,
            self.path,
            who,
            clock=lambda t: None,
            claim=lambda index, binding: None,
        )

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
