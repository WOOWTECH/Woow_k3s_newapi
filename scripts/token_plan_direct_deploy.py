"""Render an isolated deployment or a stopped private pilot. Contains no credentials or cluster client."""

import json
from hashlib import sha256
from pathlib import Path

from token_plan_direct_client import _SERVICE_IP_DIGEST
from token_plan_direct_http import POD_NETWORK

NS = "new-api-token-plan-stg"
APP = "token-plan-direct"
SERVICE = "token-plan-direct"
SUPPLIER = "token-plan-pair-member-1217"
RELEASE = {"woowtech.io/plan-release": "tp-stg-1216-v1"}
LABELS = {**RELEASE, "woowtech.io/private-inference": APP}
SERVING = {**LABELS, "woowtech.io/serves-inference": "true"}
MASTER = {
    "app.kubernetes.io/instance": "token-plan-relay-stg",
    "app.kubernetes.io/name": "newapi",
    "app.kubernetes.io/component": "master",
    "newapi.woowtech.io/serves-relay": "true",
}
IMAGE = "docker.io/library/python:3.12-alpine@sha256:cacea6413405af7efdaae645a67f890109dc8a3b5f138162491a2e56e87306a8"
MODULES = tuple(
    "direct_" + name
    for name in (
        "audit",
        "budget",
        "contract",
        "price",
        "wire",
        "client",
        "http",
        "service",
    )
)
COMMAND = ["python3", "-B", "-S", "/app/token_plan_direct_service.py"]


def _hash(value):
    return sha256(value.encode("ascii")).hexdigest()


def _resource(kind, name, namespace, labels, **data):
    version = {"NetworkPolicy": "networking.k8s.io/v1", "Deployment": "apps/v1"}.get(
        kind, "v1"
    )
    return dict(
        apiVersion=version,
        kind=kind,
        metadata={"name": name, "namespace": namespace, "labels": labels.copy()},
        **data,
    )


def _peer(labels, ns=None):
    obj = {"podSelector": {"matchLabels": labels}}
    if ns:
        obj["namespaceSelector"] = {"matchLabels": {"kubernetes.io/metadata.name": ns}}
    return obj


def _via(direction, port, peer):
    return {direction: [peer], "ports": [{"port": port, "protocol": "TCP"}]}


def ingress_policy_digest(policy):
    """SHA-256 of a NetworkPolicy spec. Compare a live object read back with
    kubectl against the ingress_policy value in the released config.json."""
    return _hash(json.dumps(policy["spec"], sort_keys=True, separators=(",", ":")))


def _ingress_policy(policy, namespace, labels, master):
    """Fail closed unless only same-namespace relay pods reach port 8080.

    The listener admits any pod address, so this rule and the channel bearer
    are the caller's identity. No ipBlock, namespaceSelector or empty peer.
    """
    relay = {"podSelector": {"matchLabels": master}}
    if not (
        policy["kind"] == "NetworkPolicy"
        and policy["metadata"]["namespace"] == namespace
        and master.get("app.kubernetes.io/component") == "master"
        and master.get("newapi.woowtech.io/serves-relay") == "true"
        and master.get("app.kubernetes.io/instance")
        and "Ingress" in policy["spec"]["policyTypes"]
        and policy["spec"]["podSelector"] == {"matchLabels": labels}
        and policy["spec"]["ingress"]
        == [{"from": [relay], "ports": [{"port": 8080, "protocol": "TCP"}]}]
    ):
        raise ValueError("unverified ingress policy")
    return ingress_policy_digest(policy)


def render(ip, workspace, instance, *, channel_secret=APP):
    return _render(ip, workspace, instance, channel_secret=channel_secret, close=None)


def render_pilot(ip, workspace, instance, *, close):
    """Fixed production resources at zero replicas. No production write path."""
    if type(close) is not int or not 0 < close <= 2**32:
        raise ValueError("pilot closing time")
    return _render(ip, workspace, instance, channel_secret=APP, close=close)


def render_tier_pilot(ip, workspace, instance, *, close, reverse=False):
    """Existing volume and key only. No initialization, automatic change or rollout."""
    if type(close) is not int or not 0 < close <= 2**32 or type(reverse) is not bool:
        raise ValueError("tier pilot parameters")
    return _render(
        ip,
        workspace,
        instance,
        channel_secret=APP,
        close=close,
        transition="lite-pilot" if reverse else "tier-pilot",
    )


def render_general(ip, workspace, instance, *, close, reverse=False):
    """Existing settled volume and key only. Rebind Pro/Max to every eligible member.

    reverse returns to the Pro/Max pilot cap, only before general traffic.
    """
    if type(close) is not int or not 0 < close <= 2**32 or type(reverse) is not bool:
        raise ValueError("general parameters")
    return _render(
        ip,
        workspace,
        instance,
        channel_secret=APP,
        close=close,
        transition="tier-general-rollback" if reverse else "tier-general",
    )


def _render(ip, workspace, instance, *, channel_secret, close, transition=None):
    """Return ordered create-only manifests. Wait for init to succeed before serving.

    No relay pod address is an input: a recreated relay keeps working without
    a new release. The bridge NetworkPolicy is digested into config.json.
    """
    if (
        type(channel_secret) is not str
        or channel_secret not in (APP, APP + "-member")
        or _hash(ip) != _SERVICE_IP_DIGEST
        or _hash(workspace)
        != "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40"
        or _hash(instance)
        != "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f"
    ):
        raise ValueError("unapproved private endpoint")

    config = {"sources": POD_NETWORK, "ip": ip}
    pilot = close is not None
    namespace, app, labels, master, supplier, claim = (
        NS,
        APP,
        LABELS,
        MASTER,
        SUPPLIER,
        APP + "-member",
    )
    if pilot:
        namespace = "new-api-token-plan-prod"
        app = claim = "token-plan-direct-pilot"
        labels = {
            "woowtech.io/plan-release": "tp-prod-1217-v1",
            "woowtech.io/private-inference": app,
        }
        master = {**MASTER, "app.kubernetes.io/instance": "token-plan-relay-prod"}
        supplier = "token-plan-pair-prod-pilot"
        channel_secret = app + "-channel"
        config.update(profile=transition or "lite-pilot", close=close)
    serving = {**labels, "woowtech.io/serves-inference": "true"}

    def _item(kind, name, ns=namespace, **data):
        return _resource(kind, name, ns, labels, **data)

    lite = {
        "app.kubernetes.io/component": "app",
        "app.kubernetes.io/instance": instance,
        "app.kubernetes.io/name": "litellm",
    }
    items = [
        _item(
            "NetworkPolicy",
            app,
            spec=dict(
                **_peer(labels),
                policyTypes=["Ingress", "Egress"],
                ingress=[_via("from", 8080, _peer(master))],
                egress=[_via("to", 4000, _peer(lite, workspace))],
            ),
        ),
        _item(
            "NetworkPolicy",
            app + "-relay",
            spec=dict(
                **_peer(master),
                policyTypes=["Egress"],
                egress=[_via("to", 8080, _peer(labels))],
            ),
        ),
        _item(
            "NetworkPolicy",
            app + ("-from-prod" if pilot else "-from-stg"),
            workspace,
            spec=dict(
                **_peer(lite),
                policyTypes=["Ingress"],
                ingress=[_via("from", 4000, _peer(labels, namespace))],
            ),
        ),
        _item(
            "PersistentVolumeClaim",
            claim,
            spec={
                "storageClassName": "longhorn",
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "128Mi"}},
            },
        ),
    ]
    config["ingress_policy"] = _ingress_policy(items[0], namespace, labels, master)
    files = {
        f"token_plan_{name}.py": Path(__file__)
        .with_name(f"token_plan_{name}.py")
        .read_text()
        for name in MODULES
    }
    files["config.json"] = json.dumps(config)
    cm = app + "-" + _hash(json.dumps(files, sort_keys=True))[:16]
    items.append(_item("ConfigMap", cm, immutable=True, data=files))

    setup = "--rebind-pilot" if transition else "--initialize"

    def pod(init):
        sources = [
            {
                "secret": {
                    "name": supplier,
                    "items": [{"key": "api-key", "path": "api-key"}],
                }
            }
        ]
        if not init:
            sources.append(
                {
                    "secret": {
                        "name": channel_secret,
                        "items": [{"key": "bearer", "path": "bearer"}],
                    }
                }
            )
        container = {
            "name": "bridge",
            "image": IMAGE,
            "imagePullPolicy": "IfNotPresent",
            "command": COMMAND + [setup if init else "--serve"],
            "resources": {
                "requests": {"cpu": "20m", "memory": "32Mi"},
                "limits": {"cpu": "400m", "memory": "128Mi"},
            },
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
            "volumeMounts": [
                {"name": "app", "mountPath": "/app", "readOnly": True},
                {"name": "auth", "mountPath": "/run/auth", "readOnly": True},
                {"name": "ledger", "mountPath": "/data"},
            ],
        }
        spec = {
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 35,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65532,
                "runAsGroup": 65532,
                "fsGroup": 65532,
                "fsGroupChangePolicy": "OnRootMismatch",
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [container],
            "volumes": [
                {"name": "app", "configMap": {"name": cm}},
                {
                    "name": "auth",
                    "projected": {"defaultMode": 0o440, "sources": sources},
                },
                {
                    "name": "ledger",
                    "persistentVolumeClaim": {"claimName": claim},
                },
            ],
        }
        if init:
            spec.update(restartPolicy="Never", activeDeadlineSeconds=180)
        else:
            container.update(
                readinessProbe={
                    "tcpSocket": {"port": 8080},
                    "periodSeconds": 3,
                    "timeoutSeconds": 2,
                }
            )
        return spec

    items.extend(
        [
            _item("Pod", app + ("-rebind" if transition else "-init"), spec=pod(True)),
            _item(
                "Deployment",
                app,
                spec={
                    "replicas": 0 if pilot else 1,
                    "strategy": {"type": "Recreate"},
                    "revisionHistoryLimit": 2,
                    "selector": {"matchLabels": serving},
                    "template": {"metadata": {"labels": serving}, "spec": pod(False)},
                },
            ),
            _item(
                "Service",
                app,
                spec={
                    "type": "ClusterIP",
                    "selector": serving,
                    "ports": [{"port": 8080, "targetPort": 8080, "protocol": "TCP"}],
                },
            ),
        ]
    )
    return items
