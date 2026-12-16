"""Explicit private service entry point. Do not initialize or replace a ledger here."""

import json
import os
import re
import stat
import sys
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from token_plan_runtime import make_server

CONFIG = Path("/etc/token-plan/service.json")
SUPPLIER = Path("/run/token-plan/supplier/api-key")
CHANNEL = Path("/run/token-plan/relay/channel")
LEDGER = Path("/var/lib/token-plan/admission.sqlite3")
EVIDENCE = Path("/run/token-plan/billing")
_FIELDS = {
    "key_label",
    "trusted_peer_ip",
    "endpoint_ids",
    "daily_nano",
    "lifetime_nano",
}
_MODELS = {"deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3-flash", "minimax/minimax-m3"}
_PRIVATE = tuple(
    IPv4Network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def _read(path, limit, secret=False):
    # Read only fixed projected file paths. Secret and ConfigMap projections use
    # atomic symlink rotation. Validate the actual opened descriptor.
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError
        if secret and stat.S_IMODE(info.st_mode) not in (0o400, 0o440):
            raise ValueError
        raw = stream.read(limit + 1)
        if len(raw) != info.st_size:
            raise ValueError
        return raw.decode("ascii")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject(_value):
    raise ValueError


def _settings():
    config = json.loads(
        _read(CONFIG, 8192),
        object_pairs_hook=_unique,
        parse_constant=_reject,
        parse_float=_reject,
    )
    if type(config) is not dict or config.keys() != _FIELDS:
        raise ValueError
    peer = config["trusted_peer_ip"]
    if type(peer) is not str or not any(IPv4Address(peer) in net for net in _PRIVATE):
        raise ValueError
    endpoints = config["endpoint_ids"]
    if (
        type(endpoints) is not dict
        or endpoints.keys() != _MODELS
        or len(set(endpoints.values())) != 3
    ):
        raise ValueError
    if not all(re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", v) for v in endpoints.values()):
        raise ValueError
    daily, total = config["daily_nano"], config["lifetime_nano"]
    if (
        type(daily) is not int
        or type(total) is not int
        or not 0 < daily <= total < 2**63
    ):
        raise ValueError
    key = _read(SUPPLIER, 256, True)
    token = _read(CHANNEL, 256, True)
    label = config["key_label"]
    if not (
        re.fullmatch(r"sk-or-v1-[A-Za-z0-9_-]{40,160}", key)
        and re.fullmatch(r"[A-Za-z0-9._~-]{24,256}", token)
        and not token.startswith("sk-")
        and label in (key[:12] + "..." + key[-3:], key[:12] + "..." + key[-4:])
    ):
        raise ValueError
    return dict(
        config,
        openrouter_key=key,
        channel_token=token,
        ledger_path=LEDGER,
        evidence_mount=EVIDENCE,
    )


def main(args):
    if args not in (["--check"], ["--serve"]):
        print("Expected --check or --serve", file=sys.stderr)
        return 2
    check = args == ["--check"]
    try:
        address = ("127.0.0.1", 0) if check else ("0.0.0.0", 8080)
        with make_server(listen_address=address, **_settings()) as server:
            if check:
                print("Preflight passed. No completion requested.")
            else:
                server.serve_forever()
    except Exception:  # noqa: BLE001 - redact external errors at the service boundary.
        print(
            "Gateway unavailable. Verify mounts, binding, budget and evidence.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main(sys.argv[1:]))
