"""The bridge identifies its caller by NetworkPolicy and bearer, never a pod IP.

Node addresses inside the pod network are refused: k3s NetworkPolicy admits
the bridge's own node, so its gateway must never face the bearer alone.

Offline: no cluster, socket or real key.
"""

import json
import sys
import unittest
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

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


def _routes(*rows):
    head = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"
    return (
        "\n".join(
            [head]
            + [
                f"eth0\t{dst}\t{gw}\t0003\t0\t0\t0\t{mask}\t0\t0\t0"
                for dst, gw, mask in rows
            ]
        )
        + "\n"
    )


# Default via 10.42.3.1, pod network via 10.42.3.1, own /24 on link.
K3S = (
    ("00000000", "01032A0A", "00000000"),
    ("00002A0A", "01032A0A", "0000FFFF"),
    ("00032A0A", "00000000", "00FFFFFF"),
)


class NodeSources(unittest.TestCase):
    def test_only_addresses_a_pod_can_hold_are_pod_sources(self):
        from ipaddress import IPv4Address

        for address, expected in (
            ("10.42.0.141", True),
            ("10.42.3.200", True),
            ("10.42.3.2", True),
            ("10.42.3.254", True),
            ("10.42.3.1", False),
            ("10.42.3.0", False),
            ("10.42.3.255", False),
            ("10.42.0.1", False),
            ("10.42.255.255", False),
            ("10.43.103.206", False),
            ("192.168.1.20", False),
        ):
            with self.subTest(address=address):
                self.assertIs(listener.pod_source(IPv4Address(address)), expected)
        for other in ("10.42.0.141", 0x0A2A008D, None):
            with self.subTest(other=other):
                self.assertFalse(listener.pod_source(other))

    def test_the_real_k3s_pod_gateway_is_verified_as_a_refused_node_source(self):
        gateway = listener.verify_node_gateway(_routes(*K3S))
        self.assertEqual(str(gateway), "10.42.3.1")
        self.assertFalse(listener.pod_source(gateway))
        for node in ("01002A0A", "01FF2A0A"):  # 10.42.0.1, 10.42.255.1
            table = _routes(("00000000", node, "00000000"))
            self.assertFalse(listener.pod_source(listener.verify_node_gateway(table)))

    def test_any_other_route_layout_fails_closed(self):
        tail = K3S[1:]
        for table in (
            _routes(("00000000", "010011AC", "00000000"), *tail),  # 172.17.0.1
            _routes(("00000000", "02032A0A", "00000000"), *tail),  # 10.42.3.2
            _routes(("00000000", "00032A0A", "00000000"), *tail),  # 10.42.3.0
            _routes(("00000000", "FF032A0A", "00000000"), *tail),  # 10.42.3.255
            _routes(("00000000", "01032B0A", "00000000"), *tail),  # 10.43.3.1
            _routes(("00000000", "00000000", "00000000"), *tail),  # no gateway
            _routes(*tail),  # no default route
            _routes(*K3S, ("00000000", "01022A0A", "00000000")),  # two defaults
            _routes(("00000000", "01032a0a", "00000000"), *tail),  # not kernel hex
            _routes(("00000000", "1032A0A", "00000000"), *tail),
            _routes(*K3S).split("\n", 1)[1],  # no header
            _routes(*K3S) + "eth0\t00000000\n",  # truncated row
            "",
            None,
            b"",
        ):
            with (
                self.subTest(table=table),
                self.assertRaisesRegex(ValueError, "^unverified node gateway$"),
            ):
                listener.verify_node_gateway(table)

    def test_the_route_table_header_is_required(self):
        # Without its header a table could lose a real row as the "header";
        # with a foreign header its columns may not mean what is parsed.
        rows = (K3S[1], K3S[0], K3S[2])
        self.assertEqual(str(listener.verify_node_gateway(_routes(*rows))), "10.42.3.1")
        body = _routes(*rows).split("\n", 1)[1]
        for table in (
            body,  # no header: the default route is not the first row
            "Iface\tGateway\tDestination\tFlags\tRefCnt\tUse\tMetric\tMask\n" + body,
            "Iface\tDestination\n" + body,
            "\n" + body,
        ):
            with (
                self.subTest(table=table),
                self.assertRaisesRegex(ValueError, "^unverified node gateway$"),
            ):
                listener.verify_node_gateway(table)

    def test_only_the_mask_zero_route_is_the_default(self):
        # A 0.0.0.0/1 route is a specific route, ignored like the pod-network
        # one: it never changes the cni0 address node traffic arrives from.
        half = ("00000000", "010011AC", "00000080")  # 0.0.0.0/1 via 172.17.0.1
        for table in (_routes(*K3S, half), _routes(half, *K3S)):
            with self.subTest(table=table):
                self.assertEqual(str(listener.verify_node_gateway(table)), "10.42.3.1")
        # Nor does a 0.0.0.0/1 route through a node gateway stand in for a
        # missing default route.
        for mask in ("00000080", "000000FF", "FFFFFFFF"):
            table = _routes(("00000000", "01032A0A", mask), *K3S[1:])
            with (
                self.subTest(mask=mask),
                self.assertRaisesRegex(ValueError, "^unverified node gateway$"),
            ):
                listener.verify_node_gateway(table)

    def test_service_maps_an_unverified_gateway_to_live_gateway(self):
        from types import SimpleNamespace

        with patch.object(
            service, "ROUTES", SimpleNamespace(read_text=lambda _: _routes(*K3S))
        ):
            self.assertIsNone(service._node_gateway())

        def unreadable(_):
            raise PermissionError("/proc/net/route")

        def undecodable(_):
            raise UnicodeDecodeError("ascii", b"\xff", 0, 1, "fixture")

        for read_text in (
            lambda _: _routes(K3S[1]),
            unreadable,
            undecodable,
        ):
            with (
                patch.object(service, "ROUTES", SimpleNamespace(read_text=read_text)),
                self.assertRaisesRegex(AdapterError, "^live_gateway$"),
            ):
                service._node_gateway()

    def test_runtime_ingress_check_is_only_the_release_shape(self):
        # The bridge cannot see the NetworkPolicy: any well-formed digest
        # starts. The live comparison is the rollout read-back, not runtime.
        with patch.object(client, "_SERVICE_IP_DIGEST", _digest(IP)):
            for digest in ("0" * 64, "f" * 64):
                config = {"ip": IP, "sources": "10.42.0.0/16", "ingress_policy": digest}
                self.assertIs(type(service.runtime(config, KEY)[0]), client.Client)



GEMINI = "gemini-3.5-flash"
TOKEN = "synthetic-channel-bearer-only"


class GeminiThroughTheRelayIdentity(unittest.TestCase):
    """Gemini adds no listener path: the same source rule guards it."""

    def setUp(self):
        self.dispatch = Mock(return_value={"result": "fixture"})
        with patch.object(listener, "_StagingServer") as bind:
            listener.make_server(listener.POD_NETWORK, TOKEN, self.dispatch, port=0)
        self.handler = bind.call_args.args[1]
        self.ids = iter(range(1, 10_000))

    def send(self, peer, *, bearer=TOKEN):
        body = json.dumps(
            {
                "model": GEMINI,
                "messages": [{"role": "user", "content": "fixture"}],
                "max_tokens": 1024,
            }
        ).encode("ascii")
        headers = {
            "Host": "token-plan-direct",
            "Authorization": None if bearer is None else "Bearer " + bearer,
            "X-Token-Plan-Request-Id": f"{next(self.ids):032x}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        frame = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            + b"".join(
                f"{key}: {value}\r\n".encode("ascii")
                for key, value in headers.items()
                if value is not None
            )
            + b"\r\n"
            + body
        )
        sock = Mock()
        sock.makefile.return_value = BytesIO(frame)
        self.handler(sock, (peer, 12345), Mock())
        raw = b"".join(call.args[0] for call in sock.sendall.call_args_list)
        head, payload = raw.split(b"\r\n\r\n", 1)
        return int(head.split(b" ", 2)[1]), json.loads(payload)

    def test_a_gemini_request_from_a_node_address_never_reaches_dispatch(self):
        for peer in ("10.42.0.1", "10.42.0.0", "10.42.3.1", "10.42.3.255"):
            for bearer in (TOKEN, None, "wrong-but-well-formed-bearer"):
                with self.subTest(peer=peer, bearer=bearer):
                    self.assertEqual(
                        self.send(peer, bearer=bearer),
                        (403, {"error": {"code": "peer"}}),
                    )
        for peer in ("10.43.103.206", "192.168.1.20", "127.0.0.1"):
            with self.subTest(peer=peer):
                self.assertEqual(self.send(peer), (403, {"error": {"code": "peer"}}))
        self.dispatch.assert_not_called()

    def test_a_gemini_request_from_any_relay_pod_address_needs_only_the_bearer(self):
        for peer in ("10.42.0.141", "10.42.3.133", "10.42.1.77"):
            with self.subTest(peer=peer):
                self.assertEqual(
                    self.send(peer, bearer="wrong-but-well-formed-bearer"),
                    (401, {"error": {"code": "authorization"}}),
                )
                self.assertEqual(self.send(peer), (200, {"result": "fixture"}))
        self.assertEqual(self.dispatch.call_count, 3)
        for call in self.dispatch.call_args_list:
            self.assertEqual(call.args[1].model, GEMINI)


class GeminiBilledRefusalMeetsTheSourceRule(unittest.TestCase):
    """A blocked Gemini reply (billed, then refused) adds no listener path either.

    The production general dispatcher with a real GeneralClient and one shared
    ledger, behind the real listener handler: a node address is refused before
    any reserve, upstream call or ledger row; a relay pod address with the exact
    bearer gets the billed refusal (502, the prompt-only charge recorded, no
    hold), and serving continues.
    """

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_token_plan_direct_gemini_refusal as refusal

        self.refusal = refusal
        # Reuse that module's ledger fixture without collecting its tests here.
        self.fx = refusal.GeneralServingContinues("test_replayed_blocked_id_keeps_its_hold")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        with patch.object(listener, "_StagingServer") as bind:
            listener.make_server(listener.POD_NETWORK, TOKEN, self.fx.send, port=0)
        self.handler = bind.call_args.args[1]
        self.ids = iter(range(1, 10_000))

    def post(self, peer, request, *, bearer=TOKEN):
        body = json.dumps(request).encode("ascii")
        headers = {
            "Host": "token-plan-direct",
            "Authorization": None if bearer is None else "Bearer " + bearer,
            "X-Token-Plan-Request-Id": f"{next(self.ids):032x}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        frame = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            + b"".join(
                f"{key}: {value}\r\n".encode("ascii")
                for key, value in headers.items()
                if value is not None
            )
            + b"\r\n"
            + body
        )
        sock = Mock()
        sock.makefile.return_value = BytesIO(frame)
        self.handler(sock, (peer, 12345), Mock())
        raw = b"".join(call.args[0] for call in sock.sendall.call_args_list)
        head, payload = raw.split(b"\r\n\r\n", 1)
        return int(head.split(b" ", 2)[1]), json.loads(payload)

    def test_a_blocked_gemini_reply_is_billed_only_from_a_relay_pod(self):
        fx = self.fx
        blocked = self.refusal.CAPTURED["safety_candidate"]
        fx.queue_gemini("safety_candidate", "chatcmpl-blocked-src")
        before = fx.budget.report()
        for peer in ("10.42.0.1", "10.42.0.0", "10.42.3.1", "10.42.3.255", "10.43.103.206"):
            for bearer in (TOKEN, None):
                with self.subTest(peer=peer, bearer=bearer):
                    self.assertEqual(
                        self.post(peer, blocked["request"], bearer=bearer),
                        (403, {"error": {"code": "peer"}}),
                    )
        self.assertEqual(
            self.post("10.42.3.133", blocked["request"], bearer="wrong-but-well-formed-bearer"),
            (401, {"error": {"code": "authorization"}}),
        )
        # Nothing reached the dispatcher: no reserve, no upstream call, no row.
        self.assertEqual(len(fx.replies), 1)
        self.assertEqual(fx.budget.report(), before)
        self.assertEqual(fx.stderr.getvalue(), "")

        self.assertEqual(
            self.post("10.42.3.133", blocked["request"]),
            (502, {"error": {"code": "dispatch_failed"}}),
        )
        self.assertEqual(fx.replies, [])
        after = fx.budget.report()
        self.assertEqual(after["pending"], 0)
        self.assertEqual(after["requests"], before["requests"] + 1)
        self.assertEqual(after["verified"], before["verified"] + 1)
        self.assertEqual(after["cost_nano"], before["cost_nano"] + 37_500)
        self.assertEqual(fx.stderr.getvalue(), "response_choice\n")
        row = fx.budget.tail()["rows"][-1]
        self.assertEqual(
            (row["model"], row["provider"], row["output_tokens"], row["cost_nano"]),
            (GEMINI, "vertex_ai", 0, 37_500),
        )

        # Serving continues, still only from a relay pod address.
        fx.queue_claude(1)
        claude = {
            "model": "woowtech-ai-claude-opus-5-5",
            "messages": [{"role": "user", "content": "x"}],
            "max_tokens": 8,
        }
        self.assertEqual(self.post("10.42.3.1", claude), (403, {"error": {"code": "peer"}}))
        self.assertEqual(len(fx.replies), 1)
        status, reply = self.post("10.42.0.141", claude)
        self.assertEqual((status, reply["model"]), (200, claude["model"]))
        self.assertEqual(fx.replies, [])
        self.assertEqual(fx.budget.report()["pending"], 0)


if __name__ == "__main__":
    unittest.main()
