"""Offline Helm contracts for the dedicated staging relay and shared releases."""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from functools import cache
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
RELEASE = "token-plan-relay-stg"
NAMESPACE = "new-api-token-plan-stg"
OVERLAY = "deploy/token-plan-private-stg.yaml"
EDGE = "token-plan-https"
HOST = f"{EDGE}.{NAMESPACE}.svc.cluster.local"
NAME = "app.kubernetes.io/name"
INSTANCE = "app.kubernetes.io/instance"
COMPONENT = "app.kubernetes.io/component"
NS_LABEL = "kubernetes.io/metadata.name"
EDGE_LABELS = {NAME: EDGE, INSTANCE: f"{RELEASE}-edge"}
RELAY_LABELS = {
    NAME: "newapi",
    INSTANCE: RELEASE,
    "newapi.woowtech.io/serves-relay": "true",
}
ODOO_LABELS = {INSTANCE: "paas-odoo-platform-stg", COMPONENT: "server"}
RELAY_IMAGE = (
    "docker.io/calciumion/new-api:v1.0.0-rc.44@"
    "sha256:67bf271602177ff31bbb4b34f20d5f33003d3108514bd23412cff66498c05a84"
)


def render(release=RELEASE, namespace=NAMESPACE, overlay=OVERLAY, overrides=None):
    args = ["helm", "template", release, "chart", "-n", namespace]
    if overlay:
        args.extend(["-f", overlay])
    if overrides:
        args.extend(["-f", "-"])
    return subprocess.run(
        args,
        cwd=ROOT,
        env={**os.environ, "KUBECONFIG": os.devnull},
        input=json.dumps(overrides) if overrides else None,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def parse_documents(output):
    # Shared renders generate random credentials offline. Keep only their identity.
    docs = []
    for doc in re.split(r"(?m)^---[ \t]*$", output):
        if not doc.strip():
            continue
        if re.search(r"(?m)^kind: Secret$", doc):
            doc = re.split(r"(?m)^(?:stringData|data):", doc)[0]
        docs.append("  -\n" + textwrap.indent(doc, "    "))
    # Batch the manifests into one values file for the same Helm YAML decoder
    # as test_apporo_values. No dependency or skipped checks on minimal CI.
    bundle = "resources:\n" + "\n".join(docs)
    try:
        import yaml
    except ModuleNotFoundError:
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import apporo_parity
        finally:
            sys.path.pop(0)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as tmp:
            tmp.write(bundle)
            tmp.flush()
            with patch.dict(os.environ, KUBECONFIG=os.devnull):
                return apporo_parity.values(tmp.name)["resources"]
    return yaml.safe_load(bundle)["resources"]


@cache
def manifests(release=RELEASE, namespace=NAMESPACE, overlay=OVERLAY):
    result = render(release, namespace, overlay)
    if result.returncode:
        raise AssertionError(result.stderr)
    objects = {}
    for doc in parse_documents(result.stdout):
        key = doc["kind"], doc["metadata"]["name"]
        if key in objects:
            raise AssertionError(f"duplicate {key}")
        if doc["metadata"].get("namespace", namespace) != namespace:
            raise AssertionError(f"{key} outside {namespace}")
        objects[key] = doc
    return objects


def peer(labels, namespace=None):
    result = {"podSelector": {"matchLabels": labels}}
    if namespace is not None:
        result["namespaceSelector"] = {"matchLabels": {NS_LABEL: namespace}}
    return result


class PrivateChartTests(unittest.TestCase):
    def test_private_profile_renders(self):
        objects = manifests()
        for kind in ("ConfigMap", "Deployment", "Service", "Certificate"):
            self.assertIn((kind, EDGE), objects.keys())
        self.assertIn(("NetworkPolicy", f"{EDGE}-traffic"), objects.keys())
        for (kind, name), doc in objects.items():
            self.assertNotIn(
                kind, {"Secret", "Namespace", "Pod", "Ingress", "Gateway", "HTTPRoute"}
            )
            self.assertFalse(
                name.endswith(
                    ("-cloudflared", "-proxy", "-test", "-slave", "-odoo-egress")
                ),
                name,
            )
            if kind == "Service":
                spec = doc["spec"]
                self.assertEqual(spec.get("type", "ClusterIP"), "ClusterIP", name)
                self.assertFalse(
                    spec.keys() & {"externalIPs", "loadBalancerIP", "externalName"}
                )
            if kind == "NetworkPolicy":
                self.assertNotIn("ipBlock", json.dumps(doc["spec"]), name)

    def test_single_rc44_master_uses_release_local_storage_and_external_secret(self):
        objects = manifests()
        master = objects["Deployment", f"{RELEASE}-master"]["spec"]
        self.assertEqual(
            (master["replicas"], master["strategy"]["type"]), (1, "Recreate")
        )
        service = objects["Service", RELEASE]["spec"]
        self.assertEqual(service["selector"], RELAY_LABELS)
        (port,) = service["ports"]
        self.assertEqual(port["port"], 3000)
        self.assertLessEqual(
            RELAY_LABELS.items(), master["template"]["metadata"]["labels"].items()
        )
        pod = master["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        (container,) = pod["containers"]
        self.assertEqual(container["image"], RELAY_IMAGE)
        (listener,) = container["ports"]
        self.assertEqual(listener["containerPort"], 3000)
        self.assertIn(port["targetPort"], (listener["name"], 3000))
        env = {entry["name"]: entry for entry in container["env"]}
        self.assertEqual(len(env), len(container["env"]))
        for key in (
            "POSTGRES_PASSWORD",
            "REDIS_PASSWORD",
            "SESSION_SECRET",
            "CRYPTO_SECRET",
        ):
            self.assertEqual(
                env[key]["valueFrom"]["secretKeyRef"],
                {"name": f"{RELEASE}-secrets", "key": key},
            )
        self.assertIn(f"@{RELEASE}-postgres:5432/", env["SQL_DSN"]["value"])
        self.assertIn(f"@{RELEASE}-valkey:6379/", env["REDIS_CONN_STRING"]["value"])
        self.assertEqual(env["SESSION_COOKIE_TRUSTED_URL"]["value"], f"https://{HOST}")
        self.assertEqual(env["TRUSTED_PROXIES"]["value"], "127.0.0.1/32")
        for key in (
            "TASK_PLUGIN_ENABLED",
            "BATCH_UPDATE_ENABLED",
            "ERROR_LOG_ENABLED",
            "GENERATE_DEFAULT_TOKEN",
        ):
            self.assertEqual(env[key]["value"], "false", key)
        self.assertIn(("StatefulSet", f"{RELEASE}-postgres"), objects.keys())
        self.assertIn(("Deployment", f"{RELEASE}-valkey"), objects.keys())
        self.assertFalse(objects["CronJob", f"{RELEASE}-pg-backup"]["spec"]["suspend"])

    def test_private_https_service_certificate_and_mounts(self):
        objects = manifests()
        cert = objects["Certificate", EDGE]["spec"]
        self.assertEqual(cert["dnsNames"], [HOST])
        self.assertEqual(cert["issuerRef"]["kind"], "Issuer")
        self.assertEqual(cert["issuerRef"]["name"], "token-plan-stg-private-ca")
        self.assertEqual(cert["secretName"], f"{EDGE}-tls")
        svc = objects["Service", EDGE]["spec"]
        self.assertEqual(svc["selector"], EDGE_LABELS)
        (port,) = svc["ports"]
        self.assertEqual((port["port"], port.get("protocol", "TCP")), (443, "TCP"))
        deployment = objects["Deployment", EDGE]["spec"]
        self.assertEqual(deployment["selector"], {"matchLabels": EDGE_LABELS})
        self.assertLessEqual(
            EDGE_LABELS.items(), deployment["template"]["metadata"]["labels"].items()
        )
        pod = deployment["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        (nginx,) = pod["containers"]
        self.assertRegex(nginx["image"], r"@sha256:[a-f0-9]{64}$")
        (listener,) = nginx["ports"]
        self.assertEqual(listener["containerPort"], 8443)
        self.assertIn(port["targetPort"], (listener["name"], 8443))
        volumes = {v["name"]: v for v in pod["volumes"]}
        mounts = {v["mountPath"]: volumes[v["name"]] for v in nginx["volumeMounts"]}
        self.assertEqual(mounts["/tls"]["secret"]["secretName"], cert["secretName"])
        self.assertEqual(mounts["/config"]["configMap"]["name"], EDGE)
        self.assertIn("/config/nginx.conf", nginx["command"] + nginx.get("args", []))

    def test_nginx_only_proxies_authenticated_chat_without_retry(self):
        config = manifests()["ConfigMap", EDGE]["data"]["nginx.conf"]
        config = re.sub(r"(?m)#.*$", "", config)
        path = "/v1/chat/completions"
        upstream = f"http://{RELEASE}.{NAMESPACE}.svc.cluster.local:3000{path}"
        self.assertEqual(re.findall(r"\bproxy_pass\s+([^;]+);", config), [upstream])
        locations = re.findall(r"\blocation\s+([^{}]+?)\s*\{", config)
        self.assertCountEqual(locations, [f"= {path}", "/"])
        config = " ".join(config.split())
        self.assertEqual(
            re.findall(
                r"proxy_set_header\s+x-token-plan-request-id\s+([^;]+);", config, re.IGNORECASE
            ),
            ["$request_id"],
        )
        self.assertNotIn("$http_x_token_plan_request_id", config.lower())
        self.assertEqual(
            re.findall(r"proxy_pass_request_headers\s+([^;]+);", config), ["off"]
        )
        for directive in (
            "listen 8443 ssl;",
            "ssl_protocols TLSv1.2 TLSv1.3;",
            "ssl_certificate /tls/tls.crt;",
            "ssl_certificate_key /tls/tls.key;",
            f"server_name {HOST};",
            f"if ($host != {HOST}) {{ return 421; }}",
            f"if ($request_uri != {path}) {{ return 404; }}",
            "if ($request_method != POST) { return 405; }",
            'if ($http_authorization = "") { return 401; }',
            "location / { return 404; }",
            "proxy_pass_request_headers off;",
            "proxy_set_header Authorization $http_authorization;",
            "proxy_pass_header X-Oneapi-Request-Id;",
            "proxy_next_upstream off;",
            "proxy_buffering off;",
            "access_log off;",
        ):
            self.assertIn(directive, config)

    def assert_traffic(self, deployment, policy, ingress, egress):
        # Kubernetes grants the union of all matching policies. Check that union
        # against actual pod labels, including the chart's separate DNS grant.
        objects = manifests()
        labels = objects["Deployment", deployment]["spec"]["template"]["metadata"][
            "labels"
        ]
        policies = {}
        for (kind, name), obj in objects.items():
            if kind != "NetworkPolicy":
                continue
            spec = obj["spec"]
            selector = spec["podSelector"]
            self.assertFalse(selector.get("matchExpressions"), name)
            if selector.get("matchLabels", {}).items() <= labels.items():
                policies[name] = spec
        self.assertCountEqual(policies[policy]["policyTypes"], ["Ingress", "Egress"])
        for direction, field, expected in (
            ("ingress", "from", ingress),
            ("egress", "to", egress),
        ):
            actual = []
            for name, spec in policies.items():
                for rule in spec.get(direction, []):
                    self.assertTrue(rule.get(field) and rule.get("ports"), name)
                    for endpoint in rule[field]:
                        # A podSelector alone is local. An empty namespaceSelector
                        # selects every namespace and must never be treated as local.
                        dest = endpoint.copy()
                        if dest.get("namespaceSelector") == {
                            "matchLabels": {NS_LABEL: NAMESPACE}
                        }:
                            del dest["namespaceSelector"]
                        for port in rule["ports"]:
                            self.assertNotIn("endPort", port)
                            actual.append(
                                (dest, port["port"], port.get("protocol", "TCP"))
                            )
            self.assertCountEqual(actual, expected, f"{deployment} {direction}")

    def test_only_staging_web_to_edge_then_same_namespace_relay(self):
        objects = manifests()
        traffic = objects["NetworkPolicy", f"{EDGE}-traffic"]["spec"]
        self.assertEqual(traffic["podSelector"], {"matchLabels": EDGE_LABELS})
        dns = peer({"k8s-app": "kube-dns"}, "kube-system")
        self.assert_traffic(
            EDGE,
            f"{EDGE}-traffic",
            [(peer(ODOO_LABELS, "paas-stg-system"), 8443, "TCP")],
            [(peer(RELAY_LABELS), 3000, "TCP"), (dns, 53, "TCP"), (dns, 53, "UDP")],
        )
        self.assert_traffic(
            f"{RELEASE}-master",
            f"{RELEASE}-app",
            [(peer(EDGE_LABELS), 3000, "TCP")],
            [
                (
                    peer({NAME: "newapi", INSTANCE: RELEASE, COMPONENT: "postgres"}),
                    5432,
                    "TCP",
                ),
                (
                    peer({NAME: "newapi", INSTANCE: RELEASE, COMPONENT: "valkey"}),
                    6379,
                    "TCP",
                ),
                (dns, 53, "TCP"),
                (dns, 53, "UDP"),
            ],
        )

    def assert_refused(self, *args, **kwargs):
        result = render(*args, **kwargs)
        self.assertNotEqual(result.returncode, 0, "unsafe configuration rendered")
        # Missing files, invalid YAML and unrelated proxy guards are not passes.
        self.assertRegex(
            result.stderr, r"(?i)execution error at .*\): .*(private|token[ -]?plan)"
        )

    def test_reserved_identity_requires_private_mode_even_without_overlay(self):
        for release, namespace in (
            (RELEASE, NAMESPACE),
            (RELEASE, "new-api-stg"),
            ("newapi", NAMESPACE),
        ):
            with self.subTest(release=release, namespace=namespace, overlay=None):
                self.assert_refused(release, namespace, None)
            with self.subTest(release=release, namespace=namespace, enabled=False):
                self.assert_refused(
                    release,
                    namespace,
                    OVERLAY,
                    {"tokenPlanPrivate": {"enabled": False}},
                )

    def test_private_overlay_cannot_target_other_releases_or_namespaces(self):
        for release, namespace in (
            ("newapi", NAMESPACE),
            (RELEASE, "new-api-stg"),
            ("newapi", "new-api"),
        ):
            with self.subTest(release=release, namespace=namespace):
                self.assert_refused(release, namespace)

    def test_private_overlay_rejects_unsafe_overrides(self):
        manifests()  # The unmodified overlay must render first.
        # Supply a valid digest and client so the ordinary proxy checks pass.
        client = {"name": "web", **peer(ODOO_LABELS, "paas-stg-system")}
        proxy = {
            "enabled": True,
            "image": {"digest": "sha256:" + "a" * 64},
            "clients": [client],
        }
        custom = {
            "name": "other",
            "namespace": "new-api-stg",
            "podLabels": {NAME: "newapi"},
        }
        for override in (
            {"cloudflared": {"enabled": True}},
            {"proxy": proxy},
            {"tests": {"enabled": True}},
            {"publicUrl": f"http://{HOST}"},
            {"publicUrl": "https://newapi-stg.woowtech.io"},
            {"networkPolicy": {"clients": [custom]}},
            {"networkPolicy": {"upstreams": [{**custom, "port": 3000}]}},
            {"newapi": {"extraEnv": {"FAKE_OPTION": "1"}}},
            {"newapi": {"env": {"FAKE_OPTION": "1"}}},
            {"newapi": {"trustedProxies": "10.42.0.0/16"}},
            {"slave": {"replicas": 1}},
            {"tokenPlanPrivate": {"enabled": "false"}},
        ):
            with self.subTest(override=override):
                self.assert_refused(overrides=override)

    def test_shared_defaults_and_woow_sites_keep_existing_routes(self):
        for namespace, site in (
            ("new-api-stg", None),
            ("new-api-stg", "deploy/woow-k3s-stg.yaml"),
            ("new-api", "deploy/woow-k3s.yaml"),
        ):
            with self.subTest(site=site):
                objects = manifests("newapi", namespace, site)
                keys = set(objects)
                self.assertFalse(any(name.startswith(EDGE) for _, name in keys))
                self.assertIn(("Secret", "newapi-secrets"), keys)
                self.assertIn(("Deployment", "newapi-cloudflared"), keys)
                self.assertIn(("Pod", "newapi-smoke"), keys)
                self.assertIn(("NetworkPolicy", "newapi-test"), keys)
                self.assertEqual(("Deployment", "newapi-proxy") in keys, bool(site))
                app = objects["NetworkPolicy", "newapi-app"]["spec"]
                components = [
                    p["podSelector"]["matchLabels"][COMPONENT]
                    for rule in app["ingress"]
                    for p in rule["from"]
                ]
                expected = ["cloudflared", "test"] + (["proxy"] if site else [])
                self.assertCountEqual(components, expected)
                (internet,) = [r for r in app["egress"] if "ipBlock" in r["to"][0]]
                self.assertEqual(internet["to"][0]["ipBlock"]["cidr"], "0.0.0.0/0")
                self.assertCountEqual([p["port"] for p in internet["ports"]], [80, 443])
                upstreams = [
                    (p["podSelector"]["matchLabels"][NAME], rule["ports"][0]["port"])
                    for rule in app["egress"]
                    for p in rule["to"]
                    if "namespaceSelector" in p
                ]
                self.assertEqual(upstreams, [("litellm", 4000)] if site else [])


if __name__ == "__main__":
    unittest.main()
