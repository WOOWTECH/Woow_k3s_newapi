"""Private runtime. Never initialize a fresh ledger during restart."""

import fcntl
import json
import os
import re
import socket
import stat
import sys
import time
from decimal import Decimal
from pathlib import Path

from token_plan_direct_audit import SpendEntry
from token_plan_direct_budget import Budget, BudgetError, GeneralBudget
from token_plan_direct_client import (
    GENERAL_LIMIT,
    PILOT_LIMIT,
    TIER_LIMIT,
    Client,
    GeneralClient,
    GeneralRollbackClient,
    PilotClient,
    TierPilotClient,
)
from token_plan_direct_contract import AdapterError, BilledRefusal
from token_plan_direct_http import POD_NETWORK, make_server, verify_node_gateway

DAILY = 100_000_000
LIFETIME = 100_000_000
DIRECTORY = Path("/data/ledger")
SECRETS = Path("/run/auth")
ROUTES = Path("/proc/net/route")
ALIAS = "woow-token-plan-pair-member-1217"
# LiteLLM 1.104 batches key increments every 10 seconds by default. A failed
# general dispatch must stay held well past that before its hold is released.
SETTLE_SECONDS = 120


def _failure(exc):
    code = str(exc) if isinstance(exc, AdapterError) else ""
    if code in {
        "usage",
        "response_metadata",
        "response_shape",
        "response_choice",
        "response_identity",
        "response_text",
        "response_message",
        "cost",
        "direct_charge",
        "direct_amount",
        "direct_model",
        "direct_deployment",
        "direct_cache",
        "direct_headers",
        "direct_counts",
    }:
        return code
    return (
        code
        if re.fullmatch(r"(?:live|lite|pilot|supplier)_[a-z_]{1,45}", code)
        else "unavailable"
    )


def dispatcher(client, budget):
    def send(request_id, prepared):
        try:
            # An async spend log may lag the most recent verified response.
            # Reject an unexpected external debit or any unrecovered hold.
            state = budget.report()
            used = client.check_key(budget.ordered_costs)
            if not client.serves(prepared.model):
                # Gemini before the key lists it: refuse with no hold or call.
                raise AdapterError("live_model_scope")
            if (
                state["pending"]
                or used > state["cost_nano"]
                or not budget.reserve(
                    request_id, prepared.model, prepared.max_cost_nano
                )
            ):
                raise AdapterError("live_frozen")
            try:
                reply, receipt = client.complete(prepared)
            except BilledRefusal as refused:
                # This ledger has no void path: record billing that verified
                # exactly, so a refused reply never leaves a permanent hold.
                budget.record(request_id, refused.receipt)
                raise
            budget.record(request_id, receipt)
            return reply
        except Exception as exc:  # noqa: BLE001  Sanitize the process boundary.
            print(_failure(exc), file=sys.stderr, flush=True)
            raise AdapterError("live_rejected") from None

    return send


def general_dispatcher(client, budget):
    """Serial dispatch for every eligible member.

    A failed call can leave one hold. Release it only after the settle time,
    when the key counter equals all verified costs and so never posted it.
    Until then, and after any unexplained debit, every request is refused.
    A reply refused after billing that verified exactly is recorded first,
    so it never leaves a hold.
    """

    def send(request_id, prepared):
        try:
            state = budget.report()
            if state["pending"]:
                budget.settled_hold(SETTLE_SECONDS)
                posted = client.check_key(budget.verified_costs)
                budget.void_settled_hold(SETTLE_SECONDS, posted)
                state = budget.report()
            used = client.check_key(budget.ordered_costs)
            if not client.serves(prepared.model):
                raise AdapterError("live_model_scope")
            if (
                state["pending"]
                or used > state["cost_nano"]
                or not budget.reserve(
                    request_id, prepared.model, prepared.max_cost_nano
                )
            ):
                raise AdapterError("live_frozen")
            try:
                reply, receipt = client.complete(prepared)
            except BilledRefusal as refused:
                # Billing verified exactly: record it so the hold settles and
                # the key counter keeps matching, then refuse this reply only.
                budget.record(request_id, refused.receipt)
                raise
            budget.record(request_id, receipt)
            return reply
        except Exception as exc:  # noqa: BLE001  Sanitize the process boundary.
            print(_failure(exc), file=sys.stderr, flush=True)
            raise AdapterError("live_rejected") from None

    return send


def _snapshot(raw, keys=frozenset(("rows", "after_nano"))):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError
        return dict(pairs)

    if len(raw) > 1_048_576:
        raise ValueError
    value = json.loads(raw, object_pairs_hook=unique, parse_float=Decimal)
    if type(value) is not dict or set(value) != keys:
        raise ValueError
    return value


# Benign general states get explicit codes, so a monitor can retry them.
_BENIGN = {
    "budget_settling": "live_settling",
    "budget_no_pending": "live_no_pending",
    "budget_counter_lagging": "live_lagging",
}


def _benign(call, *args):
    try:
        return call(*args)
    except BudgetError as exc:
        code = _BENIGN.get(str(exc))
        if code is None:
            raise
        raise AdapterError(code) from None


def _wait_for_network(ip):
    # CNI policy can converge later than container startup. No HTTP request,
    # credential, or prompt is sent by this readiness check.
    for delay in (0, 2, 4, 8, 16):
        time.sleep(delay)
        try:
            with socket.create_connection((ip, 4000), timeout=2):
                return
        except OSError:
            continue
    raise AdapterError("live_connect")


def _private_ledger():
    # A fresh fsGroup mount can add group bits. Tighten only the current
    # user's own private directory and single-link database before opening.
    for path, folder in ((DIRECTORY, True), (DIRECTORY / "budget.db", False)):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags | (os.O_DIRECTORY if folder else 0))
        try:
            info = os.fstat(fd)
            if (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o007
                or (
                    not folder
                    and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
                )
            ):
                raise AdapterError("live_ledger_owner")
            os.fchmod(fd, 0o700 if folder else 0o600)
        finally:
            os.close(fd)


_INGRESS = ("sources", "ingress_policy")


def _ingress(config):
    # The caller is identified by the NetworkPolicy plus the channel bearer,
    # not by a pod address. The bridge cannot read the NetworkPolicy: this
    # only checks the release shape. ingress_policy is the digest the renderer
    # took after its own policy guard; matching it to the live object is the
    # rollout read-back, never a runtime check. Without both fields, or with
    # any source range other than the pod network, nothing is served.
    if not (
        config["sources"] == POD_NETWORK
        and type(config["ingress_policy"]) is str
        and re.fullmatch(r"[0-9a-f]{64}", config["ingress_policy"])
    ):
        raise AdapterError("live_ingress")


def _node_gateway():
    # The listener refuses node addresses by their /24 position. Serve only
    # where this pod's real default gateway is one of them.
    try:
        verify_node_gateway(ROUTES.read_text("ascii"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise AdapterError("live_gateway") from None


def runtime(config, key):
    """The profile is in the immutable release, never in a member request."""
    if type(config) is dict and set(config) == {"ip", *_INGRESS}:
        _ingress(config)
        return Client(config["ip"], key, ALIAS), DAILY, LIFETIME
    if type(config) is dict and set(config) == {"ip", *_INGRESS, "profile", "close"}:
        _ingress(config)
        if config["profile"] == "lite-pilot":
            return (
                PilotClient(config["ip"], key, config["close"]),
                PILOT_LIMIT,
                PILOT_LIMIT,
            )
        if config["profile"] == "tier-pilot":
            return (
                TierPilotClient(config["ip"], key, config["close"]),
                TIER_LIMIT,
                TIER_LIMIT,
            )
        if config["profile"] == "tier-general":
            return (
                GeneralClient(config["ip"], key, config["close"]),
                GENERAL_LIMIT,
                GENERAL_LIMIT,
            )
        if config["profile"] == "tier-general-rollback":
            return (
                GeneralRollbackClient(config["ip"], key, config["close"]),
                TIER_LIMIT,
                TIER_LIMIT,
            )
    raise AdapterError("live_profile")


def rebind_pilot(client):
    """One-shot operator action. Never run automatically on startup."""
    if type(client) is GeneralClient:
        old, new = TIER_LIMIT, GENERAL_LIMIT
    elif type(client) is GeneralRollbackClient:
        old, new = GENERAL_LIMIT, TIER_LIMIT
    elif type(client) is TierPilotClient:
        old, new = PILOT_LIMIT, TIER_LIMIT
    elif type(client) is PilotClient:
        old, new = TIER_LIMIT, PILOT_LIMIT
    else:
        raise AdapterError("live_profile")
    with (DIRECTORY / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = Budget(DIRECTORY / "budget.db", client.key_digest, old, old)
        posted = client.check_key(ledger.ordered_costs)
        return ledger.rebind_settled_pilot(
            new, posted, general=type(client) is GeneralClient
        )


def run(mode, *, wait=False):
    os.umask(0o077)
    config = json.loads(Path("/app/config.json").read_bytes())
    client, daily, lifetime = runtime(config, (SECRETS / "api-key").read_text("ascii"))
    args = (DIRECTORY / "budget.db", client.key_digest, daily, lifetime)
    if mode == "--rebind-pilot":
        _private_ledger()
        if wait:
            _wait_for_network(config["ip"])
        return rebind_pilot(client)
    if mode == "--initialize":
        if type(client) in (TierPilotClient, GeneralClient, GeneralRollbackClient):
            raise AdapterError("live_profile")
        if wait:
            _wait_for_network(config["ip"])
        if client.check_key() != 0:
            raise AdapterError("live_nonzero")
        DIRECTORY.mkdir(mode=0o700)
        return Budget.create(*args).report()
    if mode == "--serve":
        _private_ledger()
    general = type(client) is GeneralClient
    budget = (GeneralBudget if general else Budget)(*args)
    if mode == "--report":
        return budget.report()
    if general and mode == "--tail":
        return budget.tail()
    if general and mode == "--void-pending":
        _benign(budget.settled_hold, SETTLE_SECONDS)
        posted = client.check_key(budget.verified_costs)
        # The serving dispatcher can release this hold and reserve the next
        # one between the two reads. Report that as benign, too.
        return _benign(budget.void_settled_hold, SETTLE_SECONDS, posted)
    if general and mode == "--reconcile":
        snapshot = _snapshot(
            sys.stdin.buffer.read(1_048_577),
            frozenset(("rows", "after_nano", "through_sequence")),
        )
        entries = [SpendEntry(**row) for row in snapshot["rows"]]
        posted = client.check_key(budget.verified_costs)
        return _benign(
            budget.reconcile_tail,
            entries,
            posted,
            snapshot["through_sequence"],
            snapshot["after_nano"],
        )
    if mode == "--reconcile":
        snapshot = _snapshot(sys.stdin.buffer.read(1_048_577))
        if client.check_key(budget.ordered_costs) != snapshot["after_nano"]:
            raise AdapterError("live_balance")
        entries = [SpendEntry(**row) for row in snapshot["rows"]]
        return budget.reconcile(entries, str(Decimal(snapshot["after_nano"]) / 10**9))
    if mode != "--serve":
        raise ValueError
    _node_gateway()
    with (DIRECTORY / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with make_server(
            config["sources"],
            (SECRETS / "bearer").read_text("ascii"),
            (general_dispatcher if general else dispatcher)(client, budget),
        ) as server:
            server.serve_forever()


if __name__ == "__main__":
    try:
        (command,) = sys.argv[1:]
        result = run(command, wait=True)
        if result is not None:
            print(json.dumps(result, sort_keys=True))
    except Exception as exc:  # noqa: BLE001  Sanitize the process boundary.
        print(_failure(exc), file=sys.stderr)
        sys.exit(1)
