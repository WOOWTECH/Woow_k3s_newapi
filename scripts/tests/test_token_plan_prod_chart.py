"""Offline Helm tests for production's explicitly enabled private relay."""

import json
import re
import unittest

import test_token_plan_private_chart as private

RELEASE = "token-plan-relay-prod"
NAMESPACE = "new-api-token-plan-prod"
OVERLAY = "deploy/token-plan-private-prod.yaml"
EDGE = private.EDGE
HOST = f"{EDGE}.{NAMESPACE}.svc.cluster.local"
EDGE_LABELS = {private.NAME: EDGE, private.INSTANCE: f"{RELEASE}-edge"}
RELAY_LABELS = {**private.RELAY_LABELS, private.INSTANCE: RELEASE}
ODOO_LABELS = {private.INSTANCE: "paas-odoo-platform", private.COMPONENT: "server"}
DNS = private.peer({"k8s-app": "kube-dns"}, "kube-system")
PRIVATE_ERROR = r"(?i)execution error at .*\): .*(private|token[ -]?plan)"
# The relay image staging's token-plan-relay-stg has run since 2026-12-25
# (Helm rev 3); see test_prod_uses_the_staging_proven_relay_image.
STAGING_PROVEN_RELAY = {
    "repository": "docker.io/calciumion/new-api",
    "tag": "v1.0.0-rc.53",
    "digest": "sha256:23e75ce025da34f2cbb9e5f232fb5ee8db511e01d9ccc600771cf9e2e53cec3f",
    "pullPolicy": "IfNotPresent",
}


def prod_manifests():
    return private.manifests(RELEASE, NAMESPACE, OVERLAY)


class ProdChartTests(unittest.TestCase):
    def assert_refused(self, release=RELEASE, namespace=NAMESPACE, overlay=OVERLAY, overrides=None):
        result = private.render(release, namespace, overlay, overrides)
        self.assertNotEqual(result.returncode, 0, "unsafe configuration rendered")
        self.assertRegex(result.stderr, PRIVATE_ERROR)

    def test_prod_relay_is_isolated_and_pinned(self):
        objects = prod_manifests()
        for key in (
            ("Deployment", EDGE), ("ConfigMap", EDGE), ("Certificate", EDGE),
            ("NetworkPolicy", f"{EDGE}-traffic"), ("Service", EDGE),
            ("Deployment", f"{RELEASE}-master"), ("StatefulSet", f"{RELEASE}-postgres"),
            ("Deployment", f"{RELEASE}-valkey"), ("CronJob", f"{RELEASE}-pg-backup"),
        ):
            self.assertIn(key, objects)
        master = objects["Deployment", f"{RELEASE}-master"]["spec"]
        self.assertEqual((master["replicas"], master["strategy"]["type"]), (1, "Recreate"))
        self.assertLessEqual(RELAY_LABELS.items(), master["template"]["metadata"]["labels"].items())
        pod = master["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        (relay,) = pod["containers"]
        self.assertEqual(relay["image"], private.RELAY_IMAGE)
        service = objects["Service", RELEASE]["spec"]
        (port,) = service["ports"]
        self.assertEqual(service["selector"], RELAY_LABELS)
        self.assertEqual(port["port"], 3000)
        (listener,) = relay["ports"]
        self.assertEqual(listener["containerPort"], 3000)
        self.assertIn(port["targetPort"], (3000, listener["name"]))

        env = {entry["name"]: entry for entry in relay["env"]}
        self.assertEqual(len(env), len(relay["env"]))
        for name in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "SESSION_SECRET", "CRYPTO_SECRET"):
            with self.subTest(variable=name):
                self.assertNotIn("value", env[name])
                self.assertEqual(env[name]["valueFrom"]["secretKeyRef"]["name"], f"{RELEASE}-secrets")
                self.assertEqual(env[name]["valueFrom"]["secretKeyRef"]["key"], name)
        self.assertIn(f"@{RELEASE}-postgres:5432/", env["SQL_DSN"]["value"])
        self.assertIn(f"@{RELEASE}-valkey:6379/", env["REDIS_CONN_STRING"]["value"])
        self.assertEqual(env["SESSION_COOKIE_TRUSTED_URL"]["value"], f"https://{HOST}")
        self.assertEqual(env["TRUSTED_PROXIES"]["value"], "127.0.0.1/32")
        for name in ("TASK_PLUGIN_ENABLED", "BATCH_UPDATE_ENABLED", "ERROR_LOG_ENABLED",
                     "GENERATE_DEFAULT_TOKEN"):
            self.assertEqual(env[name]["value"], "false")
        self.assertFalse(objects["CronJob", f"{RELEASE}-pg-backup"]["spec"]["suspend"])

    def test_prod_has_no_public_ingress_or_rendered_secret(self):
        objects = prod_manifests()
        allowed_kinds = {
            "ConfigMap", "Certificate", "Deployment", "StatefulSet", "CronJob",
            "Service", "NetworkPolicy", "PersistentVolumeClaim",
        }
        for (kind, name), obj in objects.items():
            with self.subTest(kind=kind, name=name):
                self.assertIn(kind, allowed_kinds)
                self.assertTrue(name == EDGE or name.startswith((f"{RELEASE}-", f"{EDGE}-"))
                                or name == RELEASE)
                self.assertFalse(name.endswith(("-cloudflared", "-proxy", "-slave", "-test",
                                                "-smoke", "-odoo-egress")))
                if kind == "Service":
                    spec = obj["spec"]
                    self.assertEqual(spec.get("type", "ClusterIP"), "ClusterIP")
                    self.assertFalse(spec.keys() & {
                        "externalIPs", "loadBalancerIP", "loadBalancerClass", "externalName",
                    })
                    self.assertTrue(all("nodePort" not in port for port in spec["ports"]))
                if kind == "NetworkPolicy":
                    self.assertNotIn("ipBlock", json.dumps(obj["spec"]))
                if kind in {"Deployment", "StatefulSet", "CronJob"}:
                    spec = obj["spec"]
                    if kind == "CronJob":
                        spec = spec["jobTemplate"]["spec"]
                    pod = spec["template"]["spec"]
                    self.assertFalse(pod.get("hostNetwork", False))
                    for container in pod["containers"] + pod.get("initContainers", []):
                        self.assertTrue(all("hostPort" not in port for port in container.get("ports", [])))
        for staging in (private.RELEASE, private.NAMESPACE, "paas-stg-system",
                        "paas-odoo-platform-stg", "token-plan-stg-private-ca"):
            self.assertNotIn(staging, json.dumps(objects_as_list(objects)))

    def test_prod_private_tls_and_chat_only_entry(self):
        objects = prod_manifests()
        cert = objects["Certificate", EDGE]["spec"]
        self.assertEqual(cert["dnsNames"], [HOST])
        self.assertEqual(cert["issuerRef"], {
            "kind": "Issuer", "name": "token-plan-prod-private-ca", "group": "cert-manager.io",
        })
        self.assertEqual(cert["secretName"], f"{EDGE}-tls")

        service = objects["Service", EDGE]["spec"]
        self.assertEqual(service["selector"], EDGE_LABELS)
        (port,) = service["ports"]
        self.assertEqual((port["port"], port.get("protocol", "TCP")), (443, "TCP"))
        deployment = objects["Deployment", EDGE]["spec"]
        self.assertEqual(deployment["selector"], {"matchLabels": EDGE_LABELS})
        self.assertLessEqual(EDGE_LABELS.items(), deployment["template"]["metadata"]["labels"].items())
        pod = deployment["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        (nginx,) = pod["containers"]
        (listener,) = nginx["ports"]
        self.assertEqual(listener["containerPort"], 8443)
        self.assertIn(port["targetPort"], (8443, listener["name"]))
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        mounts = {mount["mountPath"]: mount for mount in nginx["volumeMounts"]}
        self.assertTrue(mounts["/tls"]["readOnly"])
        self.assertEqual(volumes[mounts["/tls"]["name"]]["secret"]["secretName"], cert["secretName"])
        self.assertEqual(volumes[mounts["/config"]["name"]]["configMap"]["name"], EDGE)

        config = objects["ConfigMap", EDGE]["data"]["nginx.conf"]
        config = re.sub(r"(?m)#.*$", "", config)
        path = "/v1/chat/completions"
        upstream = f"http://{RELEASE}.{NAMESPACE}.svc.cluster.local:3000{path}"
        self.assertEqual(re.findall(r"\bproxy_pass\s+([^;]+);", config), [upstream])
        self.assertCountEqual(re.findall(r"\blocation\s+([^{}]+?)\s*\{", config), [f"= {path}", "/"])
        config = " ".join(config.split())
        for directive in (
            "listen 8443 ssl;", "ssl_protocols TLSv1.2 TLSv1.3;",
            "ssl_certificate /tls/tls.crt;", "ssl_certificate_key /tls/tls.key;",
            f"server_name {HOST};", f"if ($host != {HOST}) {{ return 421; }}",
            f"if ($request_uri != {path}) {{ return 404; }}",
            "if ($request_method != POST) { return 405; }",
            'if ($http_authorization = "") { return 401; }',
            "location / { return 404; }",
            "proxy_pass_request_headers off;",
            "proxy_set_header Authorization $http_authorization;",
            "proxy_next_upstream off;", "proxy_buffering off;", "access_log off;",
        ):
            self.assertIn(directive, config)
        header = r"proxy_set_header\s+x-token-plan-request-id\s+([^;]+);"
        self.assertEqual(re.findall(header, config, re.IGNORECASE), ["$request_id"])

    def assert_traffic(self, objects, deployment, policy_name, ingress, egress):
        labels = objects["Deployment", deployment]["spec"]["template"]["metadata"]["labels"]
        matched = {}
        for (kind, name), obj in objects.items():
            if kind != "NetworkPolicy":
                continue
            spec = obj["spec"]
            selector = spec["podSelector"]
            self.assertFalse(selector.get("matchExpressions"), name)
            if selector.get("matchLabels", {}).items() <= labels.items():
                matched[name] = spec
        self.assertIn(policy_name, matched)
        self.assertCountEqual(matched[policy_name]["policyTypes"], ["Ingress", "Egress"])
        for direction, field, expected in (("ingress", "from", ingress), ("egress", "to", egress)):
            actual = []
            for name, spec in matched.items():
                for rule in spec.get(direction, []):
                    self.assertTrue(rule.get(field) and rule.get("ports"), name)
                    for endpoint in rule[field]:
                        local = {"matchLabels": {private.NS_LABEL: NAMESPACE}}
                        peer = dict(endpoint)
                        if peer.get("namespaceSelector") == local:
                            del peer["namespaceSelector"]
                        for port in rule["ports"]:
                            self.assertNotIn("endPort", port)
                            actual.append((peer, port["port"], port.get("protocol", "TCP")))
            self.assertCountEqual(actual, expected, f"{deployment} {direction}")

    def test_only_prod_odoo_server_can_enter_and_relay_has_no_supplier_egress(self):
        objects = prod_manifests()
        dns = [(DNS, 53, "TCP"), (DNS, 53, "UDP")]
        self.assert_traffic(
            objects, EDGE, f"{EDGE}-traffic",
            [(private.peer(ODOO_LABELS, "paas-system"), 8443, "TCP")],
            [(private.peer(RELAY_LABELS), 3000, "TCP"), *dns],
        )
        self.assert_traffic(
            objects, f"{RELEASE}-master", f"{RELEASE}-app",
            [(private.peer(EDGE_LABELS), 3000, "TCP")],
            [
                (private.peer({private.NAME: "newapi", private.INSTANCE: RELEASE,
                               private.COMPONENT: component}), port, "TCP")
                for component, port in (("postgres", 5432), ("valkey", 6379))
            ] + dns,
        )

    def test_reserved_coordinates_and_both_boolean_opt_ins_are_required(self):
        for release, namespace in (
            (RELEASE, NAMESPACE), (RELEASE, "new-api"), ("newapi", NAMESPACE),
            (RELEASE, private.NAMESPACE), (private.RELEASE, NAMESPACE),
        ):
            with self.subTest(release=release, namespace=namespace):
                self.assert_refused(release, namespace, None)
        for flags in (
            {"enabled": False}, {"production": False}, {"production": None},
            {"enabled": "true"}, {"production": "true"}, {"production": 1},
        ):
            with self.subTest(flags=flags):
                self.assert_refused(overrides={"tokenPlanPrivate": flags})
        self.assert_refused(
            "newapi", "new-api", None, {"tokenPlanPrivate": {"production": True}},
        )

    def test_cross_environment_overlays_fail_closed(self):
        for release, namespace, overlay, override in (
            (RELEASE, NAMESPACE, private.OVERLAY, None),
            (private.RELEASE, private.NAMESPACE, OVERLAY, None),
            (private.RELEASE, private.NAMESPACE, private.OVERLAY,
             {"tokenPlanPrivate": {"production": True}}),
            (RELEASE, private.NAMESPACE, OVERLAY, None),
            (private.RELEASE, NAMESPACE, OVERLAY, None),
            (RELEASE, "new-api", OVERLAY, None),
            ("newapi", NAMESPACE, OVERLAY, None),
            ("newapi", "new-api", OVERLAY, None),
        ):
            with self.subTest(release=release, namespace=namespace, overlay=overlay):
                self.assert_refused(release, namespace, overlay, override)

    def test_staging_without_prod_opt_in_and_shared_sites_keep_their_profiles(self):
        original = private.manifests()
        self.assertEqual(original["Certificate", EDGE]["spec"]["dnsNames"], [private.HOST])
        self.assertEqual(original["Certificate", EDGE]["spec"]["issuerRef"]["name"],
                         "token-plan-stg-private-ca")
        option = {"tokenPlanPrivate": {"production": False}}
        result = private.render(overrides=option)
        self.assertEqual(result.returncode, 0, result.stderr)
        explicit = {(doc["kind"], doc["metadata"]["name"]): doc
                    for doc in private.parse_documents(result.stdout)}
        self.assertEqual(explicit, original)
        for namespace, overlay in (("new-api", "deploy/woow-k3s.yaml"),
                                   ("new-api-stg", "deploy/woow-k3s-stg.yaml")):
            with self.subTest(namespace=namespace):
                shared = private.manifests("newapi", namespace, overlay)
                self.assertNotIn(("Service", EDGE), shared)
                self.assertIn(("Deployment", "newapi-cloudflared"), shared)
                self.assertIn(("Deployment", "newapi-proxy"), shared)

    def test_prod_rejects_unsafe_extra_configuration(self):
        custom = {"name": "other", "namespace": "paas-system", "podLabels": {private.NAME: "other"}}
        proxy = {
            "enabled": True, "image": {"digest": "sha256:" + "a" * 64},
            "clients": [{"name": "web", **private.peer(ODOO_LABELS, "paas-system")}],
        }
        for override in (
            {"cloudflared": {"enabled": True}}, {"proxy": proxy}, {"tests": {"enabled": True}},
            {"monitoring": {"enabled": True}}, {"retention": {"enabled": True}},
            {"encryptedBackup": {"enabled": True}}, {"slave": {"replicas": 1}},
            {"publicUrl": f"http://{HOST}"}, {"publicUrl": f"https://{private.HOST}"},
            {"networkPolicy": {"clients": [custom]}},
            {"networkPolicy": {"upstreams": [{**custom, "port": 443}]}},
            {"newapi": {"env": {"FAKE_OPTION": "1"}}},
            {"newapi": {"extraEnv": {"FAKE_OPTION": "1"}}},
            {"newapi": {"trustedProxies": "10.42.0.0/16"}},
            {"backup": {"enabled": False}}, {"backup": {"suspend": True}},
        ):
            with self.subTest(override=override):
                self.assert_refused(overrides=override)

    def test_prod_rejects_missing_malformed_and_unapproved_relay_digest(self):
        for digest in ("", "wrong", "sha256:" + "0" * 64, "sha256:" + "a" * 64):
            with self.subTest(digest=digest):
                self.assert_refused(overrides={"newapi": {"image": {"digest": digest}}})

    def test_name_overrides_cannot_change_reserved_prod_resource_names(self):
        for field in ("nameOverride", "fullnameOverride"):
            with self.subTest(field=field):
                self.assert_refused(overrides={field: "unexpected-relay"})

    def test_prod_uses_the_staging_proven_relay_image(self):
        """Production's relay runs exactly the image staging's relay already ran.

        Replaces test_prod_uses_the_contract_tested_staging_image, which
        required tests/contract/reports/<tag>_3947d2b08d08.json for the relay
        pin. 2026-12-26 本人同意以 stg 實跑證據取代 NA-03 報告
        （PROD-ALIGN D1／§4.1-9）: the evidence for v1.0.0-rc.53 is
        token-plan-relay-stg Helm rev 3, live since 2026-12-25 10:55 +08, whose
        values deploy/token-plan-private-stg.yaml now records.

        The protection stays: the pin is spelled out below, staging's committed
        values must render it, production must render the same image, and the
        chart still refuses any other repository, tag, digest or pull policy.
        A new relay image needs a reviewed change here (and its staging run or
        NA-03 report), not just matching values.
        """
        (stg_relay,) = private.manifests()["Deployment", f"{private.RELEASE}-master"][
            "spec"]["template"]["spec"]["containers"]
        (relay,) = prod_manifests()["Deployment", f"{RELEASE}-master"][
            "spec"]["template"]["spec"]["containers"]
        pin = STAGING_PROVEN_RELAY
        image = f"{pin['repository']}:{pin['tag']}@{pin['digest']}"
        self.assertEqual(image, private.RELAY_IMAGE)
        self.assertEqual(stg_relay["image"], image)
        self.assertEqual(relay["image"], stg_relay["image"])
        self.assertEqual(relay["imagePullPolicy"], pin["pullPolicy"])
        rc44 = "sha256:67bf271602177ff31bbb4b34f20d5f33003d3108514bd23412cff66498c05a84"
        for image_override in (
            {"repository": "example.invalid/relay"},
            {"tag": "latest"},
            {"tag": "v1.0.0-rc.52"},
            {"pullPolicy": "Always"},
            {"tag": "v1.0.0-rc.44", "digest": rc44},
            {"digest": rc44},
        ):
            with self.subTest(image=image_override):
                self.assert_refused(overrides={"newapi": {"image": image_override}})


def objects_as_list(objects):
    return list(objects.values())


if __name__ == "__main__":
    unittest.main()
