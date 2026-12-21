"""No cluster access, no real keys or charges."""

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_direct_client as client
import token_plan_direct_deploy as deploy
import token_plan_direct_service as service
from token_plan_direct_contract import AdapterError
from token_plan_direct_price import DEPLOYMENTS

IP = "10.43.5.4"
INGRESS = {"sources": "10.42.0.0/16", "ingress_policy": "e" * 64}
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
END = int(NOW.timestamp()) + 2 * 86400
KEY = "sk-fixture-dedicated-only-012345"


def pilot():
    with patch.object(client, "_SERVICE_IP_DIGEST", sha256(IP.encode()).hexdigest()):
        return client.PilotClient(IP, KEY, END)


class PilotTests(unittest.TestCase):
    def test_scope_expiry_and_key_counter(self):
        transport = pilot()
        info = {
            "key_alias": client.PILOT_ALIAS,
            "models": list(DEPLOYMENTS),
            "blocked": False,
            "rpm_limit": 6,
            "tpm_limit": 16384,
            "expires": (NOW + timedelta(days=35)).isoformat(),
            "spend": 0,
            "max_budget": 15,
        }

        def read(**changes):
            with (
                patch.object(client, "datetime", wraps=datetime) as clock,
                patch.object(
                    transport,
                    "_call",
                    return_value=(
                        {"key": transport.key_digest, "info": dict(info, **changes)},
                        None,
                    ),
                ),
            ):
                clock.now.return_value = NOW
                return transport.check_key()

        self.assertEqual(read(), 0)
        self.assertEqual(read(spend="14.999999999"), 14999999999)
        for bad in [
            {"key_alias": client._ALIAS},
            {"models": list(DEPLOYMENTS)[:1]},
            {"blocked": True},
            {"max_budget": 1},
            {"max_budget": 80},
            {"spend": "15.000000001"},
            {"expires": (NOW + timedelta(days=32)).isoformat()},
            {"expires": (NOW + timedelta(days=36)).isoformat()},
            {"budget_duration": "1d"},
            {"fallbacks": ["other"]},
        ]:
            with self.subTest(bad=bad), self.assertRaises(AdapterError):
                read(**bad)
        with self.assertRaises(AdapterError):
            client.aggregate_nano("0.100000001", None)

    def test_no_implicit_upgrade_from_staging(self):
        with (
            patch.object(client, "_SERVICE_IP_DIGEST", sha256(IP.encode()).hexdigest()),
            self.assertRaises(AdapterError),
        ):
            client.Client(IP, KEY, client.PILOT_ALIAS)
        for data in (
            {"profile": "typo"},
            {"close": END},
            {"profile": "lite-pilot", "close": False},
            {"profile": "lite-pilot", "close": END, "cap": 90},
        ):
            with self.assertRaises((AdapterError, ValueError)):
                service.runtime({"ip": IP, **INGRESS, **data}, KEY)
        with patch.object(
            client, "_SERVICE_IP_DIGEST", sha256(IP.encode()).hexdigest()
        ):
            actual, day, total = service.runtime(
                {"ip": IP, **INGRESS, "profile": "lite-pilot", "close": END}, KEY
            )
        self.assertIsInstance(actual, client.PilotClient)
        self.assertEqual((day, total), (15_000_000_000, 15_000_000_000))

    def test_render_only_a_closed_production_scope(self):
        real = deploy._hash
        pins = {
            "fixture-workspace": "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40",
            "fixture-instance": "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f",
        }
        with (
            patch.object(deploy, "_SERVICE_IP_DIGEST", real(IP)),
            patch.object(deploy, "_hash", side_effect=lambda v: pins.get(v, real(v))),
        ):
            args = (IP, "fixture-workspace", "fixture-instance")
            items = deploy.render_pilot(*args, close=END)
            stage = deploy.render(*args)
            for value in (None, 0, True, 1.5, "tomorrow", 2**62):
                with self.assertRaises(ValueError):
                    deploy.render_pilot(*args, close=value)
        self.assertEqual([x["kind"] for x in stage], [x["kind"] for x in items])
        a, b, ingress, vol, cm, init, deployment, svc = items
        self.assertEqual(deployment["spec"]["replicas"], 0)
        self.assertEqual(stage[6]["spec"]["replicas"], 1)
        config = json.loads(cm["data"]["config.json"])
        self.assertEqual(
            config,
            {
                "ip": IP,
                "sources": "10.42.0.0/16",
                "ingress_policy": deploy.ingress_policy_digest(a),
                "profile": "lite-pilot",
                "close": END,
            },
        )
        self.assertTrue(cm["immutable"])
        self.assertEqual(
            init["spec"]["volumes"][2]["persistentVolumeClaim"]["claimName"],
            vol["metadata"]["name"],
        )
        self.assertIn(
            "prod",
            ingress["spec"]["ingress"][0]["from"][0]["namespaceSelector"][
                "matchLabels"
            ]["kubernetes.io/metadata.name"],
        )
        self.assertEqual(ingress["metadata"]["namespace"], "fixture-workspace")
        self.assertEqual(
            a["spec"]["ingress"][0]["from"][0]["podSelector"], b["spec"]["podSelector"]
        )
        self.assertEqual(
            svc["spec"]["selector"], deployment["spec"]["selector"]["matchLabels"]
        )
        self.assertEqual(svc["spec"]["type"], "ClusterIP")
        for obj in items:
            self.assertNotIn("stg", json.dumps(obj.get("spec", {})))
            if obj != ingress:
                self.assertEqual(
                    obj["metadata"]["namespace"], "new-api-token-plan-prod"
                )
        pod = deployment["spec"]["template"]["spec"]
        self.assertEqual(
            [x["secret"]["name"] for x in pod["volumes"][1]["projected"]["sources"]],
            ["token-plan-pair-prod-pilot", "token-plan-direct-pilot-channel"],
        )
        self.assertEqual(len(init["spec"]["volumes"][1]["projected"]["sources"]), 1)
        self.assertNotIn(KEY, json.dumps(items))
