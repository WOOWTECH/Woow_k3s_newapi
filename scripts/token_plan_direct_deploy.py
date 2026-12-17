"""Render a staging-only private deployment. Contains no credentials or cluster client."""

import json
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from token_plan_direct_client import _SERVICE_IP_DIGEST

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


def _item(kind, name, namespace=NS, **data):
    version = {"NetworkPolicy": "networking.k8s.io/v1", "Deployment": "apps/v1"}.get(
        kind, "v1"
    )
    return dict(
        apiVersion=version,
        kind=kind,
        metadata={"name": name, "namespace": namespace, "labels": LABELS.copy()},
        **data,
    )


def _peer(labels, ns=None):
    obj = {"podSelector": {"matchLabels": labels}}
    if ns:
        obj["namespaceSelector"] = {"matchLabels": {"kubernetes.io/metadata.name": ns}}
    return obj


def _via(direction, port, peer):
    return {direction: [peer], "ports": [{"port": port, "protocol": "TCP"}]}


def render(peer, ip, workspace, instance, *, channel_secret=APP):
    """Return ordered create-only manifests. Wait for init to succeed before serving."""
    if (
        type(channel_secret) is not str
        or channel_secret not in (APP, APP + "-member")
        or type(peer) is not str
        or IPv4Address(peer) not in IPv4Network("10.42.0.0/16")
        or _hash(ip) != _SERVICE_IP_DIGEST
        or _hash(workspace)
        != "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40"
        or _hash(instance)
        != "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f"
    ):
        raise ValueError("unapproved staging endpoint")
    lite = {
        "app.kubernetes.io/component": "app",
        "app.kubernetes.io/instance": instance,
        "app.kubernetes.io/name": "litellm",
    }
    items = [
        _item(
            "NetworkPolicy",
            APP,
            spec=dict(
                **_peer(LABELS),
                policyTypes=["Ingress", "Egress"],
                ingress=[_via("from", 8080, _peer(MASTER))],
                egress=[_via("to", 4000, _peer(lite, workspace))],
            ),
        ),
        _item(
            "NetworkPolicy",
            APP + "-relay",
            spec=dict(
                **_peer(MASTER),
                policyTypes=["Egress"],
                egress=[_via("to", 8080, _peer(LABELS))],
            ),
        ),
        _item(
            "NetworkPolicy",
            APP + "-from-stg",
            workspace,
            spec=dict(
                **_peer(lite),
                policyTypes=["Ingress"],
                ingress=[_via("from", 4000, _peer(LABELS, NS))],
            ),
        ),
        _item(
            "PersistentVolumeClaim",
            APP + "-member",
            spec={
                "storageClassName": "longhorn",
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "128Mi"}},
            },
        ),
    ]
    files = {
        f"token_plan_{name}.py": Path(__file__)
        .with_name(f"token_plan_{name}.py")
        .read_text()
        for name in MODULES
    }
    files["config.json"] = json.dumps({"peer": peer, "ip": ip})
    cm = APP + "-" + _hash(json.dumps(files, sort_keys=True))[:16]
    items.append(_item("ConfigMap", cm, immutable=True, data=files))

    def pod(init):
        sources = [
            {
                "secret": {
                    "name": SUPPLIER,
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
            "command": COMMAND + ["--initialize" if init else "--serve"],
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
                    "persistentVolumeClaim": {"claimName": APP + "-member"},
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
            _item("Pod", APP + "-init", spec=pod(True)),
            _item(
                "Deployment",
                APP,
                spec={
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "revisionHistoryLimit": 2,
                    "selector": {"matchLabels": SERVING},
                    "template": {"metadata": {"labels": SERVING}, "spec": pod(False)},
                },
            ),
            _item(
                "Service",
                SERVICE,
                spec={
                    "type": "ClusterIP",
                    "selector": SERVING,
                    "ports": [{"port": 8080, "targetPort": 8080, "protocol": "TCP"}],
                },
            ),
        ]
    )
    return items
