"""Offline tests. Synthetic, previously settled Lite ledger only."""

import fcntl
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_direct_budget as ledger
import token_plan_direct_client as client
import token_plan_direct_deploy as deploy
import token_plan_direct_service as service
from token_plan_direct_contract import AdapterError
from token_plan_direct_price import OPUS, SONNET
from token_plan_direct_audit import ResponseEvidence, SpendEntry

IP = "10.43.0.18"
KEY = "sk-synthetic-two-members-09876"
CLOSE = int(datetime.now(timezone.utc).timestamp()) + 86400
LITE, TIERS = 15_000_000_000, 50_000_000_000
CONFIG = dict(
    ip=IP,
    sources="10.42.0.0/16",
    ingress_policy="c" * 64,
    close=CLOSE,
    profile="tier-pilot",
)


class TierPilot(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "DIRECTORY", self.dir))
        digest = sha256(IP.encode()).hexdigest()
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", digest))
        self.enterContext(patch.object(deploy, "_SERVICE_IP_DIGEST", digest))
        self.path = self.dir / "budget.db"
        self.digest = sha256(KEY.encode()).hexdigest()
        self.original = ledger.Budget.create(self.path, self.digest, LITE, LITE)
        self.info = dict(
            key_alias=client.PILOT_ALIAS,
            models=[OPUS, SONNET],
            rpm_limit=6,
            tpm_limit=16384,
            blocked=False,
            max_budget=50,
            spend="0.000168",
            expires=(datetime.now(timezone.utc) + timedelta(days=34)).isoformat(),
        )

    def client(self, config=CONFIG):
        return service.runtime(config, KEY)[0]

    def record(self, *, settle=True):
        self.original.reserve("same-request", OPUS, 300000)
        response = ResponseEvidence(
            request_id_sha256="c" * 64,
            model=OPUS,
            provider="anthropic",
            deployment_id_sha256="d" * 64,
            input_tokens=27,
            output_tokens=3,
            cost_nano=168000,
            non_billed=False,
            full_json=True,
            stream=False,
            retries=0,
            fallbacks=0,
            cache_hit=False,
        )
        self.original.record("same-request", response)
        if settle:
            self.original.reconcile(
                [
                    SpendEntry(
                        request_id_sha256="c" * 64,
                        model=OPUS,
                        provider="anthropic",
                        deployment_id_sha256="d" * 64,
                        input_tokens=27,
                        output_tokens=3,
                        cost_nano=168000,
                    )
                ],
                "0.000168",
            )

    def change(self, target=TIERS, **info):
        cfg = CONFIG if target == TIERS else dict(CONFIG, profile="lite-pilot")
        c = self.client(cfg)
        with patch.object(
            c,
            "_call",
            return_value=({"key": self.digest, "info": dict(self.info, **info)}, None),
        ):
            return service.rebind_pilot(c)

    def test_in_place_promotion_and_reversal_retain_cost_and_replay_protection(self):
        self.record()
        for cap in (TIERS, LITE):
            report = self.change(cap, max_budget=cap // 10**9)
            self.assertEqual(report["reconciled"], 1)
            self.assertEqual(report["cost_nano"], 168000)
            self.assertEqual(
                (report["daily_nano"], report["lifetime_nano"]), (cap, cap)
            )
            reopened = ledger.Budget(self.path, self.digest, cap, cap)
            with self.assertRaisesRegex(ledger.BudgetError, "duplicate"):
                reopened.reserve("same-request", OPUS, 1)
            with self.assertRaisesRegex(ledger.BudgetError, "daily"):
                reopened.reserve("second", OPUS, cap - 168000 + 1)
            with self.assertRaisesRegex(ledger.BudgetError, "binding"):
                self.change(cap, max_budget=cap // 10**9)

    def test_empty_pending_and_unreconciled_never_change_limits(self):
        with self.assertRaises(ValueError):
            self.change(spend="0")
        self.record(settle=False)
        with self.assertRaises(ValueError):
            self.change()
        self.original.reserve("unresolved", SONNET, 1200)
        with self.assertRaises(ValueError):
            self.change()
        self.assertEqual(self.original.report()["held_nano"], 301200)

    def test_wrong_budget_missing_identity_overrides_and_spend_drift(self):
        self.record()
        for change in (
            dict(max_budget=15),
            dict(max_budget=80),
            dict(spend="0"),
            dict(key_alias="different"),
            dict(expires=datetime.now(timezone.utc).isoformat()),
            dict(budget_duration="1d"),
            dict(num_retries=1),
            dict(blocked=True),
        ):
            with (
                self.subTest(change=change),
                self.assertRaises((ValueError, AdapterError)),
            ):
                self.change(**change)
        self.assertEqual(self.original.report()["lifetime_nano"], LITE)
        for cfg in (
            dict(CONFIG, cap=TIERS),
            dict(CONFIG, profile="unknown"),
            dict(CONFIG, close=False),
        ):
            with self.assertRaises(AdapterError):
                self.client(cfg)
        with (self.dir / "writer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.change()
        self.assertEqual(self.original.report()["lifetime_nano"], LITE)

    def test_explicit_tier_renderer_stopped_reuses_identity_and_does_not_initialize(
        self,
    ):
        hashes = deploy._hash
        pins = {
            "mock-ws": "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40",
            "mock-app": "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f",
        }
        with patch.object(
            deploy, "_hash", side_effect=lambda s: pins.get(s, hashes(s))
        ):
            args = (IP, "mock-ws", "mock-app")
            old = deploy.render_pilot(*args, close=CLOSE)
            new = deploy.render_tier_pilot(*args, close=CLOSE)
            reverse = deploy.render_tier_pilot(*args, close=CLOSE, reverse=True)
            self.assertEqual(reverse[4], old[4])
            self.assertEqual(
                reverse[5]["spec"]["containers"][0]["command"][-1], "--rebind-pilot"
            )
            with self.assertRaises(ValueError):
                deploy.render_tier_pilot(*args, close=CLOSE, reverse=1)
            for bad in (0, True, "later", None):
                with self.assertRaises(ValueError):
                    deploy.render_tier_pilot(*args, close=bad)
        self.assertEqual(new[:4], old[:4])
        self.assertEqual(new[7], old[7])
        self.assertEqual(new[6]["spec"]["replicas"], 0)
        self.assertEqual(
            json.loads(new[4]["data"]["config.json"]),
            dict(CONFIG, ingress_policy=deploy.ingress_policy_digest(new[0])),
        )
        self.assertTrue(new[4]["immutable"])
        self.assertNotEqual(new[4]["metadata"]["name"], old[4]["metadata"]["name"])
        self.assertEqual(
            new[5]["spec"]["containers"][0]["command"][-1], "--rebind-pilot"
        )
        self.assertEqual(
            new[6]["spec"]["template"]["spec"]["volumes"][1:],
            old[6]["spec"]["template"]["spec"]["volumes"][1:],
        )
        self.assertNotIn(KEY, json.dumps(new))

    def test_reversal_refuses_to_lose_spend_or_admit_foreign_key(self):
        self.record()
        self.change()
        enlarged = ledger.Budget(self.path, self.digest, TIERS, TIERS)
        with self.assertRaises(ledger.BudgetError):
            enlarged.rebind_settled_pilot(LITE, LITE + 1)
        with self.assertRaises(ledger.BudgetError):
            enlarged.rebind_settled_pilot(80_000_000_000, 168000)
        self.assertEqual(enlarged.report()["cost_nano"], 168000)
        with self.assertRaises(ledger.BudgetError):
            service.rebind_pilot(client.PilotClient(IP, KEY + "2", CLOSE))
        with self.assertRaises(AdapterError):
            service.rebind_pilot(client.Client(IP, KEY, service.ALIAS))

    def test_tier_profile_never_initializes_empty_storage(self):
        c = self.client()
        with (
            patch.object(
                service.Path, "read_bytes", return_value=json.dumps(CONFIG).encode()
            ),
            patch.object(service.Path, "read_text", return_value=KEY),
            patch.object(
                client.TierPilotClient, "check_key", side_effect=AssertionError
            ),
        ):
            with self.assertRaisesRegex(AdapterError, "live_profile"):
                service.run("--initialize")
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            service.rebind_pilot(c)
        self.assertFalse(self.path.exists())
