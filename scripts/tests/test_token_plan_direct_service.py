"""Offline coverage of the direct staging manifest, dispatcher and operations."""

import fcntl
import io
import json
import sys
import unittest
from contextlib import redirect_stderr
from dataclasses import asdict, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_direct_deploy as deploy
import token_plan_direct_service as service
from token_plan_direct_audit import ResponseEvidence, SpendEntry
from token_plan_direct_budget import Budget
from token_plan_direct_contract import AdapterError, prepare_request

SOURCES = "10.42.0.0/16"
POLICY = "d" * 64
# /proc/net/route of a k3s pod on the node owning 10.42.3.0/24.
K3S_ROUTES = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t01032A0A\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    "eth0\t00002A0A\t01032A0A\t0003\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    "eth0\t00032A0A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
)
IP = "192.0.2.99"
WORKSPACE = "fixture-workspace"
INSTANCE = "fixture-litellm"
MODEL = "woowtech-ai-claude-opus-5-5"
OTHER_MODEL = "woowtech-ai-claude-sonnet-5-5"
REQUEST = "1" * 32
NEXT = "2" * 32
KEY_DIGEST = "a" * 64
COST = 188_000
REPLY = {"choices": [{"message": {"content": "synthetic answer"}}]}
EVIDENCE = ResponseEvidence(
    request_id_sha256="b" * 64,
    model=MODEL,
    provider="anthropic",
    deployment_id_sha256="c" * 64,
    input_tokens=27,
    output_tokens=4,
    cost_nano=COST,
    non_billed=False,
    full_json=True,
    stream=False,
    retries=0,
    fallbacks=0,
    cache_hit=False,
)


def _render(*args, **kwargs):
    real_hash = deploy._hash
    aliases = {
        WORKSPACE: "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40",
        INSTANCE: "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f",
    }

    def fixture_hash(value):
        return aliases[value] if value in aliases else real_hash(value)

    with (
        patch.object(deploy, "_hash", side_effect=fixture_hash),
        patch.object(deploy, "_SERVICE_IP_DIGEST", real_hash(IP)),
    ):
        return deploy.render(*args, **kwargs)


def _spend_row():
    return asdict(
        SpendEntry(
            request_id_sha256=EVIDENCE.request_id_sha256,
            model=EVIDENCE.model,
            provider=EVIDENCE.provider,
            deployment_id_sha256=EVIDENCE.deployment_id_sha256,
            input_tokens=EVIDENCE.input_tokens,
            output_tokens=EVIDENCE.output_tokens,
            cost_nano=EVIDENCE.cost_nano,
        )
    )


class ManifestTests(unittest.TestCase):
    def test_private_routes_are_exact_tcp_peers(self):
        rules = [
            item
            for item in _render(IP, WORKSPACE, INSTANCE)
            if item["kind"] == "NetworkPolicy"
        ]
        bridge, relay, supplier = rules
        lite = {
            "app.kubernetes.io/component": "app",
            "app.kubernetes.io/instance": INSTANCE,
            "app.kubernetes.io/name": "litellm",
        }
        for rule, namespace, selector, directions in (
            (bridge, deploy.NS, deploy.LABELS, {"Ingress", "Egress"}),
            (relay, deploy.NS, deploy.MASTER, {"Egress"}),
            (supplier, WORKSPACE, lite, {"Ingress"}),
        ):
            self.assertEqual(rule["metadata"]["namespace"], namespace)
            self.assertEqual(rule["spec"]["podSelector"], {"matchLabels": selector})
            self.assertEqual(set(rule["spec"]["policyTypes"]), directions)

        def via(direction, port, labels, namespace=None):
            peer = {"podSelector": {"matchLabels": labels}}
            if namespace is not None:
                peer["namespaceSelector"] = {
                    "matchLabels": {"kubernetes.io/metadata.name": namespace}
                }
            return [{direction: [peer], "ports": [{"port": port, "protocol": "TCP"}]}]

        self.assertEqual(bridge["spec"]["ingress"], via("from", 8080, deploy.MASTER))
        self.assertEqual(bridge["spec"]["egress"], via("to", 4000, lite, WORKSPACE))
        self.assertEqual(relay["spec"]["egress"], via("to", 8080, deploy.LABELS))
        self.assertEqual(
            supplier["spec"]["ingress"], via("from", 4000, deploy.LABELS, deploy.NS)
        )

    def test_init_precedes_single_writer_and_is_unselected(self):
        objects = _render(IP, WORKSPACE, INSTANCE)
        self.assertEqual(
            [item["kind"] for item in objects],
            [
                "NetworkPolicy",
                "NetworkPolicy",
                "NetworkPolicy",
                "PersistentVolumeClaim",
                "ConfigMap",
                "Pod",
                "Deployment",
                "Service",
            ],
        )
        claim, config, init, deployment, svc = objects[3:]
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteOnce"])
        spec = deployment["spec"]
        self.assertEqual(
            (spec["replicas"], spec["strategy"]), (1, {"type": "Recreate"})
        )
        self.assertEqual(
            svc["spec"],
            {
                "type": "ClusterIP",
                "selector": spec["selector"]["matchLabels"],
                "ports": [{"port": 8080, "targetPort": 8080, "protocol": "TCP"}],
            },
        )
        serving_labels = spec["template"]["metadata"]["labels"]
        self.assertEqual(svc["spec"]["selector"], serving_labels)
        self.assertTrue(
            any(
                init["metadata"]["labels"].get(key) != value
                for key, value in serving_labels.items()
            )
        )
        self.assertEqual(init["spec"]["restartPolicy"], "Never")
        self.assertEqual(init["spec"]["activeDeadlineSeconds"], 180)

        for pod, cmd, auth in (
            (init["spec"], "--initialize", [deploy.SUPPLIER]),
            (spec["template"]["spec"], "--serve", [deploy.SUPPLIER, deploy.APP]),
        ):
            self.assertIs(pod["automountServiceAccountToken"], False)
            self.assertIs(pod["enableServiceLinks"], False)
            self.assertFalse(pod.get("hostNetwork"))
            self.assertEqual(
                pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"}
            )
            self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
            (container,) = pod["containers"]
            self.assertEqual(container["image"], deploy.IMAGE)
            self.assertEqual(container["command"], [*deploy.COMMAND, cmd])
            self.assertEqual(
                container["securityContext"],
                {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "capabilities": {"drop": ["ALL"]},
                },
            )
            self.assertFalse({"env", "envFrom", "ports"} & container.keys())
            volumes = {item["name"]: item for item in pod["volumes"]}
            self.assertEqual(
                volumes["app"]["configMap"]["name"], config["metadata"]["name"]
            )
            self.assertEqual(
                volumes["ledger"]["persistentVolumeClaim"]["claimName"],
                claim["metadata"]["name"],
            )
            projected = volumes["auth"]["projected"]
            self.assertEqual(projected["defaultMode"], 0o440)
            self.assertEqual(
                [item["secret"]["name"] for item in projected["sources"]], auth
            )
            (auth_mount,) = [
                item for item in container["volumeMounts"] if item["name"] == "auth"
            ]
            self.assertIs(auth_mount["readOnly"], True)

    def test_config_map_uses_only_direct_sources_and_is_content_addressed(self):
        def config_for():
            return next(
                obj
                for obj in _render(IP, WORKSPACE, INSTANCE)
                if obj["kind"] == "ConfigMap"
            )

        config = config_for()
        self.assertIs(config["immutable"], True)
        bridge = _render(IP, WORKSPACE, INSTANCE)[0]
        self.assertEqual(
            json.loads(config["data"]["config.json"]),
            {
                "sources": SOURCES,
                "ip": IP,
                "ingress_policy": deploy.ingress_policy_digest(bridge),
            },
        )
        modules = {f"token_plan_{module}.py" for module in deploy.MODULES}
        self.assertEqual(set(config["data"]), modules | {"config.json"})
        self.assertTrue(all(name.startswith("token_plan_direct_") for name in modules))
        expected_hash = sha256(
            json.dumps(config["data"], sort_keys=True).encode()
        ).hexdigest()
        self.assertEqual(
            config["metadata"]["name"], deploy.APP + "-" + expected_hash[:16]
        )
        self.assertEqual(config_for(), config)

    def test_invalid_pins_are_refused_and_member_bearer_is_only_in_serve(self):
        for args, kwargs in (
            (("192.0.2.100", WORKSPACE, INSTANCE), {}),
            ((IP, "other-workspace", INSTANCE), {}),
            ((IP, WORKSPACE, "other-instance"), {}),
            ((IP, WORKSPACE, INSTANCE), {"channel_secret": "unrelated-secret"}),
        ):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                _render(*args, **kwargs)
        objects = _render(
            IP, WORKSPACE, INSTANCE, channel_secret=deploy.APP + "-member"
        )
        self.assertEqual(
            len(objects[-3]["spec"]["volumes"][1]["projected"]["sources"]), 1
        )
        auth = objects[-2]["spec"]["template"]["spec"]["volumes"][1]["projected"][
            "sources"
        ]
        self.assertEqual(
            auth[1]["secret"],
            {
                "name": deploy.APP + "-member",
                "items": [{"key": "bearer", "path": "bearer"}],
            },
        )


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root / "ledger"
        self.path = self.directory / "budget.db"
        self.args = (self.path, KEY_DIGEST, service.DAILY, service.LIFETIME)
        self.prepared = prepare_request(
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "synthetic prompt"}],
            }
        )
        self.other = prepare_request(
            {
                "model": OTHER_MODEL,
                "messages": [{"role": "user", "content": "fixture"}],
            }
        )
        self.client = Mock(spec=service.Client)
        self.client.key_digest = KEY_DIGEST
        self.client.check_key.return_value = 0
        self.client.complete.return_value = (REPLY, EVIDENCE)
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("network disallowed"))
        )
        self.enterContext(patch.object(service, "DIRECTORY", self.directory))
        self.enterContext(
            patch.object(
                service, "ROUTES", SimpleNamespace(read_text=lambda _: K3S_ROUTES)
            )
        )
        self.enterContext(patch.object(service.os, "umask"))
        self.enterContext(
            patch.object(
                service,
                "Path",
                return_value=SimpleNamespace(
                    read_bytes=lambda: json.dumps(
                        {"ip": IP, "sources": SOURCES, "ingress_policy": POLICY}
                    ).encode(),
                ),
            )
        )
        secrets = MagicMock()
        secrets.__truediv__.side_effect = lambda name: SimpleNamespace(
            read_text=lambda encoding: {
                "api-key": "synthetic-key",
                "bearer": "synthetic-bearer",
            }[name],
        )
        self.enterContext(patch.object(service, "SECRETS", secrets))
        self.enterContext(patch.object(service, "Client", return_value=self.client))

    def create(self):
        self.directory.mkdir(mode=0o700)
        return Budget.create(*self.args)

    def snapshot(self, rows, after=COST):
        payload = json.dumps({"rows": rows, "after_nano": after}).encode()
        return patch.object(
            service.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload))
        )

    def test_dispatch_reserves_before_send_and_restart_refuses_replay(self):
        budget = self.create()

        def complete(prepared):
            self.assertIs(prepared, self.prepared)
            state = Budget(*self.args).report()
            self.assertEqual(state["pending"], 1)
            self.assertEqual(state["held_nano"], prepared.max_cost_nano)
            return REPLY, EVIDENCE

        self.client.complete.side_effect = complete
        self.assertEqual(
            service.dispatcher(self.client, budget)(REQUEST, self.prepared), REPLY
        )
        persisted = Budget(*self.args)
        report = persisted.report()
        self.assertEqual(
            (report["pending"], report["verified"], report["cost_nano"]), (0, 1, COST)
        )
        self.assertEqual(report["held_nano"], self.prepared.max_cost_nano)

        def key_used(ordered):
            self.assertEqual(ordered(), [COST])
            return COST

        self.client.check_key.side_effect = key_used
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            service.dispatcher(self.client, persisted)(REQUEST, self.prepared)
        self.client.complete.assert_called_once()
        self.assertEqual(persisted.report(), report)

    def test_unknown_transport_and_unrecordable_reply_hold_across_restart(self):
        for fault in ("transport", "record"):
            with self.subTest(fault=fault):
                # Each scenario has a fresh tiny ledger and its own binding.
                path = self.root / (fault + ".sqlite")
                args = (path, KEY_DIGEST, service.DAILY, service.LIFETIME)
                budget = Budget.create(*args)
                self.client.complete.reset_mock()
                self.client.complete.side_effect = (
                    TimeoutError("private payload marker")
                    if fault == "transport"
                    else None
                )
                if fault == "record":
                    self.client.complete.return_value = (REPLY, object())
                with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                    service.dispatcher(self.client, budget)(REQUEST, self.prepared)
                reopened = Budget(*args)
                self.assertEqual(reopened.report()["pending"], 1)
                self.assertEqual(
                    reopened.report()["held_nano"], self.prepared.max_cost_nano
                )
                with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                    service.dispatcher(self.client, reopened)(NEXT, self.other)
                with self.assertRaisesRegex(ValueError, "^budget_pending$"):
                    reopened.reconcile([], "0")
                self.client.complete.assert_called_once_with(self.prepared)
        self.assertNotIn("private payload marker", self.stderr.getvalue())

    def test_lagging_spend_allows_next_distinct_request_with_budget_headroom(self):
        budget = self.create()
        opus, sonnet = (
            prepare_request(
                {
                    "model": model,
                    "messages": [{"role": "user", "content": "fixture"}],
                    "max_tokens": 8,
                }
            )
            for model in (MODEL, OTHER_MODEL)
        )
        self.assertEqual(service.dispatcher(self.client, budget)(REQUEST, opus), REPLY)
        reopened = Budget(*self.args)

        def lagged(ordered):
            self.assertEqual(ordered(), [COST])
            return 0

        self.client.check_key.side_effect = lagged
        self.client.complete.return_value = (
            REPLY,
            replace(
                EVIDENCE,
                model=OTHER_MODEL,
                request_id_sha256="d" * 64,
                cost_nano=0,
                non_billed=True,
            ),
        )
        self.assertEqual(service.dispatcher(self.client, reopened)(NEXT, sonnet), REPLY)
        self.assertEqual(reopened.ordered_costs(), [COST, 0])
        self.assertEqual(
            reopened.report()["held_nano"], opus.max_cost_nano + sonnet.max_cost_nano
        )
        self.assertEqual(
            self.client.complete.call_args_list, [call(opus), call(sonnet)]
        )

    def test_external_debit_and_denied_reserve_block_dispatch(self):
        for reason, spend, admitted in (("external", 1, True), ("cap", 0, False)):
            with self.subTest(reason=reason):
                budget = Mock(spec=Budget)
                budget.report.return_value = {"pending": 0, "cost_nano": 0}
                budget.reserve.return_value = admitted
                self.client.check_key.return_value = spend
                with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                    service.dispatcher(self.client, budget)(REQUEST, self.prepared)
                if reason == "external":
                    budget.reserve.assert_not_called()
                else:
                    budget.reserve.assert_called_once_with(
                        REQUEST, MODEL, self.prepared.max_cost_nano
                    )
                budget.record.assert_not_called()
        self.client.complete.assert_not_called()

    def test_initialization_is_explicit_zero_balance_and_create_only(self):
        self.client.check_key.return_value = 1
        with self.assertRaisesRegex(AdapterError, "^live_nonzero$"):
            service.run("--initialize")
        self.assertFalse(self.directory.exists())
        self.client.check_key.return_value = 0
        self.assertEqual(service.run("--initialize")["requests"], 0)
        self.assertEqual(service.run("--report")["held_nano"], 0)
        with self.assertRaises(FileExistsError):
            service.run("--initialize")
        self.assertEqual(service.run("--report"), Budget(*self.args).report())
        self.client.complete.assert_not_called()

    def test_reconcile_requires_live_balance_and_complete_receipt_projection(self):
        budget = self.create()
        service.dispatcher(self.client, budget)(REQUEST, self.prepared)
        initial = budget.report()
        with (
            self.snapshot([_spend_row()]),
            self.assertRaisesRegex(AdapterError, "^live_balance$"),
        ):
            service.run("--reconcile")
        self.assertEqual(budget.report(), initial)

        self.client.check_key.return_value = COST
        with self.snapshot([]), self.assertRaises(ValueError):
            service.run("--reconcile")
        self.assertEqual(budget.report(), initial)

        with self.snapshot([_spend_row()]):
            result = service.run("--reconcile")
        self.assertEqual(
            (result["pending"], result["reconciled"], result["held_nano"]), (0, 1, 0)
        )
        self.assertEqual(result["cost_nano"], COST)
        self.assertEqual(budget.report()["lifetime_used_nano"], COST)
        self.client.complete.assert_called_once()
        self.assertEqual(self.client.check_key.call_args.args[0](), [COST])

    def test_no_missing_ledger_bootstrap_and_exclusive_writer(self):
        with patch.object(service, "make_server") as server:
            with self.assertRaises(FileNotFoundError):
                service.run("--serve")
            self.assertFalse(self.directory.exists())
            self.client.check_key.assert_not_called()
            server.assert_not_called()

            self.create()
            with (self.directory / "writer.lock").open("a") as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    service.run("--serve")
            server.assert_not_called()

            def check_lock():
                with (
                    (self.directory / "writer.lock").open("a") as challenger,
                    self.assertRaises(BlockingIOError),
                ):
                    fcntl.flock(challenger, fcntl.LOCK_EX | fcntl.LOCK_NB)

            server.return_value.__enter__.return_value.serve_forever.side_effect = (
                check_lock
            )
            service.run("--serve")
            sources, token, dispatch = server.call_args.args
            self.assertEqual((sources, token), (SOURCES, "synthetic-bearer"))
            self.assertTrue(callable(dispatch))
            server.return_value.__exit__.assert_called_once()

    def test_serve_refuses_before_binding_unless_the_node_gateway_is_refused(self):
        self.create()
        docker = K3S_ROUTES.replace("01032A0A", "010011AC", 2)  # 172.17.0.1
        pod_like = K3S_ROUTES.replace("01032A0A", "02032A0A", 2)  # 10.42.3.2

        def missing(_):
            raise FileNotFoundError("/proc/net/route")

        for routes in (
            SimpleNamespace(read_text=lambda _: docker),
            SimpleNamespace(read_text=lambda _: pod_like),
            SimpleNamespace(read_text=lambda _: ""),
            SimpleNamespace(read_text=missing),
        ):
            with (
                self.subTest(routes=routes),
                patch.object(service, "ROUTES", routes),
                patch.object(service, "make_server") as server,
                self.assertRaisesRegex(AdapterError, "^live_gateway$"),
            ):
                service.run("--serve")
            server.assert_not_called()
        self.assertEqual(service._failure(AdapterError("live_gateway")), "live_gateway")

    def test_private_ledger_tightens_mode_and_rejects_aliased_database(self):
        self.create()
        self.directory.chmod(0o750)
        self.path.chmod(0o640)
        service._private_ledger()
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        alias = self.directory / "alias"
        alias.hardlink_to(self.path)
        with self.assertRaisesRegex(AdapterError, "^live_ledger_owner$"):
            service._private_ledger()
        alias.unlink()
        self.path.rename(alias)
        self.path.symlink_to(alias)
        with self.assertRaises(OSError):
            service._private_ledger()


class OperationInputTests(unittest.TestCase):
    def test_snapshot_bounds_raw_input_and_rejects_duplicate_keys(self):
        self.assertEqual(
            service._snapshot(b'{"rows":[],"after_nano":1.25}'),
            {"rows": [], "after_nano": Decimal("1.25")},
        )
        for raw in (
            b"",
            b"[]",
            b'{"rows":[]}',
            b'{"rows":[{"a":1,"a":2}],"after_nano":0}',
            b'{"rows":[],"after_nano":0,"after_nano":1}',
            b" " * 1_048_577,
        ):
            with self.subTest(size=len(raw)), self.assertRaises(ValueError):
                service._snapshot(raw)

    def test_network_wait_is_bounded_tcp_only_using_mocks(self):
        with (
            patch.object(service.time, "sleep") as sleep,
            patch.object(
                service.socket, "create_connection", side_effect=OSError
            ) as connect,
            self.assertRaisesRegex(AdapterError, "^live_connect$"),
        ):
            service._wait_for_network(IP)
        self.assertEqual(sleep.call_args_list, [call(n) for n in (0, 2, 4, 8, 16)])
        self.assertEqual(connect.call_args_list, [call((IP, 4000), timeout=2)] * 5)

    def test_failure_codes_are_sanitized(self):
        self.assertEqual(
            service._failure(AdapterError("live_rejected")), "live_rejected"
        )
        for error in (
            ValueError("live_rejected"),
            AdapterError("live_secret=fixture"),
            RuntimeError("Bearer fixture"),
            AdapterError("budget_storage"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(service._failure(error), "unavailable")


if __name__ == "__main__":
    unittest.main()
