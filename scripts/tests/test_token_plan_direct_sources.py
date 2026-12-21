"""The bridge identifies its caller by NetworkPolicy and bearer, never a pod IP.

Offline: no cluster, socket or real key.
"""

import json
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_direct_client as client
import token_plan_direct_deploy as deploy
import token_plan_direct_http as listener
import token_plan_direct_service as service
from token_plan_direct_contract import AdapterError

IP = "10.43.0.18"
CLOSE = 1_900_000_000
KEY = "sk-fixture-dedicated-only-012345"
PINS = {
    "mock-ws": "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40",
    "mock-app": "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f",
}


def _digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def _renders():
    real = deploy._hash
    with (
        patch.object(deploy, "_SERVICE_IP_DIGEST", _digest(IP)),
        patch.object(deploy, "_hash", side_effect=lambda v: PINS.get(v, real(v))),
    ):
        args = (IP, "mock-ws", "mock-app")
        return {
            "stg": deploy.render(*args),
            "stg-member": deploy.render(*args, channel_secret=deploy.APP + "-member"),
            "lite-pilot": deploy.render_pilot(*args, close=CLOSE),
            "tier-pilot": deploy.render_tier_pilot(*args, close=CLOSE),
            "lite-reverse": deploy.render_tier_pilot(*args, close=CLOSE, reverse=True),
            "tier-general": deploy.render_general(*args, close=CLOSE),
            "general-rollback": deploy.render_general(*args, close=CLOSE, reverse=True),
        }


def _render_stg():
    real = deploy._hash
    with (
        patch.object(deploy, "_SERVICE_IP_DIGEST", _digest(IP)),
        patch.object(deploy, "_hash", side_effect=lambda v: PINS.get(v, real(v))),
    ):
        return deploy.render(IP, "mock-ws", "mock-app")


class RenderedIngress(unittest.TestCase):
    def test_no_relay_pod_address_is_an_input_or_in_the_release(self):
        for name, items in _renders().items():
            with self.subTest(name=name):
                (cm,) = [x for x in items if x["kind"] == "ConfigMap"]
                config = json.loads(cm["data"]["config.json"])
                self.assertNotIn("peer", config)
                self.assertEqual(config["sources"], "10.42.0.0/16")
                self.assertEqual(config["ip"], IP)
                self.assertEqual(
                    config["ingress_policy"], deploy.ingress_policy_digest(items[0])
                )
                # Upstream stays the digest-pinned Service address, unchanged.
                self.assertEqual(_digest(config["ip"]), _digest(IP))

    def test_bridge_ingress_is_only_same_namespace_relay_pods_on_8080(self):
        for name, items in _renders().items():
            policies = [x for x in items if x["kind"] == "NetworkPolicy"]
            bridge, relay, supplier = policies
            (deployment,) = [x for x in items if x["kind"] == "Deployment"]
            serving = deployment["spec"]["template"]["metadata"]["labels"]
            namespace = bridge["metadata"]["namespace"]
            master = bridge["spec"]["ingress"][0]["from"][0]["podSelector"][
                "matchLabels"
            ]
            with self.subTest(name=name):
                self.assertEqual(deployment["metadata"]["namespace"], namespace)
                self.assertEqual(relay["metadata"]["namespace"], namespace)
                self.assertEqual(
                    set(bridge["spec"]["policyTypes"]), {"Ingress", "Egress"}
                )
                # The policy selects every serving pod of the bridge.
                selector = bridge["spec"]["podSelector"]["matchLabels"]
                self.assertLessEqual(selector.items(), serving.items())
                self.assertEqual(
                    bridge["spec"]["ingress"],
                    [
                        {
                            "from": [{"podSelector": {"matchLabels": master}}],
                            "ports": [{"port": 8080, "protocol": "TCP"}],
                        }
                    ],
                )
                self.assertEqual(master["app.kubernetes.io/component"], "master")
                self.assertEqual(master["newapi.woowtech.io/serves-relay"], "true")
                self.assertEqual(master["app.kubernetes.io/name"], "newapi")
                self.assertTrue(
                    master["app.kubernetes.io/instance"].startswith("token-plan-relay-")
                )
                # Relay egress is only to the bridge; the supplier admits only it.
                self.assertEqual(relay["spec"]["podSelector"], {"matchLabels": master})
                self.assertEqual(
                    relay["spec"]["egress"],
                    [
                        {
                            "to": [{"podSelector": {"matchLabels": selector}}],
                            "ports": [{"port": 8080, "protocol": "TCP"}],
                        }
                    ],
                )
                self.assertEqual(
                    supplier["spec"]["ingress"][0]["from"][0]["namespaceSelector"],
                    {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
                )
                rendered = json.dumps(policies)
                for loose in ("ipBlock", "0.0.0.0", "10.42.", '"from": []', "{}"):
                    self.assertNotIn(loose, rendered)
                self.assertNotIn("hostNetwork", json.dumps(deployment))

    def test_production_pilot_relay_selector_is_the_live_relay(self):
        bridge = _renders()["tier-general"][0]
        self.assertEqual(bridge["metadata"]["namespace"], "new-api-token-plan-prod")
        self.assertEqual(
            bridge["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"],
            {
                "app.kubernetes.io/component": "master",
                "app.kubernetes.io/instance": "token-plan-relay-prod",
                "app.kubernetes.io/name": "newapi",
                "newapi.woowtech.io/serves-relay": "true",
            },
        )

    def test_a_widened_or_missing_ingress_rule_refuses_to_render(self):
        real_peer = deploy._peer

        def any_namespace(labels, ns=None):
            obj = real_peer(labels, ns)
            obj.setdefault("namespaceSelector", {})
            return obj

        def any_pod(labels, ns=None):
            if labels.get("app.kubernetes.io/component") == "master":
                return {}
            return real_peer(labels, ns)

        real_via = deploy._via

        def with_ip_block(direction, port, peer):
            rule = real_via(direction, port, peer)
            if direction == "from" and port == 8080:
                rule["from"].append({"ipBlock": {"cidr": "0.0.0.0/0"}})
            return rule

        def other_port(direction, port, peer):
            return real_via(direction, 8081 if port == 8080 else port, peer)

        for patcher in (
            patch.object(deploy, "_peer", side_effect=any_namespace),
            patch.object(deploy, "_peer", side_effect=any_pod),
            patch.object(deploy, "_via", side_effect=with_ip_block),
            patch.object(deploy, "_via", side_effect=other_port),
            patch.object(
                deploy,
                "MASTER",
                {
                    k: v
                    for k, v in deploy.MASTER.items()
                    if k != "newapi.woowtech.io/serves-relay"
                },
            ),
            patch.object(
                deploy,
                "MASTER",
                dict(deploy.MASTER, **{"app.kubernetes.io/component": "worker"}),
            ),
        ):
            with (
                self.subTest(patcher=patcher),
                patcher,
                self.assertRaisesRegex(ValueError, "^unverified ingress policy$"),
            ):
                _render_stg()

    def test_policy_digest_is_canonical_for_a_live_read_back(self):
        bridge = _render_stg()[0]
        live = json.loads(json.dumps(bridge))
        # kubectl output reorders keys and adds metadata; the spec digest holds.
        live["metadata"].update(uid="fixture", resourceVersion="1", generation=1)
        live["spec"] = dict(reversed(list(live["spec"].items())))
        self.assertEqual(
            deploy.ingress_policy_digest(live), deploy.ingress_policy_digest(bridge)
        )
        changed = json.loads(json.dumps(bridge))
        changed["spec"]["ingress"][0]["ports"][0]["port"] = 8081
        self.assertNotEqual(
            deploy.ingress_policy_digest(changed), deploy.ingress_policy_digest(bridge)
        )


class RuntimeConfig(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", _digest(IP)))
        self.base = {
            "ip": IP,
            "sources": "10.42.0.0/16",
            "ingress_policy": "a" * 64,
            "profile": "tier-general",
            "close": CLOSE,
        }

    def test_new_release_shape_starts(self):
        actual, day, total = service.runtime(self.base, KEY)
        self.assertIsInstance(actual, client.GeneralClient)
        self.assertEqual((day, total), (client.GENERAL_LIMIT, client.GENERAL_LIMIT))
        staging = {k: self.base[k] for k in ("ip", "sources", "ingress_policy")}
        self.assertIs(type(service.runtime(staging, KEY)[0]), client.Client)

    def test_a_pinned_peer_release_shape_no_longer_starts(self):
        old = {k: v for k, v in self.base.items() if k not in service._INGRESS}
        for config in (
            dict(old, peer="10.42.0.141"),
            dict(self.base, peer="10.42.0.141"),
            {"ip": IP, "peer": "10.42.0.141"},
            {k: v for k, v in self.base.items() if k != "ingress_policy"},
            {k: v for k, v in self.base.items() if k != "sources"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaisesRegex(AdapterError, "^live_profile$"),
            ):
                service.runtime(config, KEY)

    def test_any_other_source_range_or_policy_digest_fails_closed(self):
        for change in (
            {"sources": "10.42.0.141/32"},
            {"sources": "10.42.0.141"},
            {"sources": "0.0.0.0/0"},
            {"sources": "10.42.0.0/24"},
            {"sources": None},
            {"ingress_policy": ""},
            {"ingress_policy": "A" * 64},
            {"ingress_policy": "a" * 63},
            {"ingress_policy": "a" * 64 + "\n"},
            {"ingress_policy": None},
            {"ingress_policy": ["a" * 64]},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(AdapterError, "^live_ingress$"),
            ):
                service.runtime(dict(self.base, **change), KEY)

    def test_failure_code_is_reported_through_the_sanitized_boundary(self):
        self.assertEqual(service._failure(AdapterError("live_ingress")), "live_ingress")

    def test_listener_and_runtime_share_one_pod_network(self):
        self.assertIs(service.POD_NETWORK, listener.POD_NETWORK)
        self.assertIs(deploy.POD_NETWORK, listener.POD_NETWORK)


if __name__ == "__main__":
    unittest.main()
