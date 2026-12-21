"""One-attempt LiteLLM transport for the private Token Plan bridge.

The caller owns the isolated network, key checks, admission and settlement.
This client returns response evidence, not proof of a posted debit.
"""

import math
import re
import socket
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
from threading import Timer
from time import monotonic

import token_plan_direct_wire as http
from token_plan_direct_audit import ResponseEvidence
from token_plan_direct_contract import (
    AdapterError,
    BilledRefusal,
    PreparedRequest,
    validate_response,
    verify_billing,
)
from token_plan_direct_price import (
    DEPLOYMENTS,
    GEMINI,
    MODEL_NAMES,
    OPUS,
    SONNET,
    validate_cost,
)

_SERVICE_IP_DIGEST = "c7053e7122069db3e29da8f440ec2b14de0e427ea4afe077af1a3da79a7a2f22"
_PORT = 4000
_ALIAS = "woow-token-plan-pair-member-1217"
_BUDGET_NANO = 100_000_000
_MAX_KEY_LIFETIME = 86400
_KEY = re.compile(r"sk-[A-Za-z0-9_.-]{16,100}", re.ASCII)
_PROVIDER_PREFIXES = ("sk-or-", "sk-proj-", "sk-svcacct-", "sk-ant-", "sk-admin-")
_UNIT_ROUNDOFF = 2.0**-53
_MAX_FLOAT_BOUND_NANO = 99
_AMOUNT = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,20})?(?:[eE][+-]?[0-9]{1,2})?", re.ASCII)
# The bridge key lists exactly the Claude pair, or the pair and Gemini. This
# bridge accepts both, so the key may gain Gemini at any time after it serves.
# Earlier bridges accept only the pair: grant Gemini only once this bridge is
# live, and remove it from the key before rolling the bridge back.
_KEY_MODELS = (sorted((OPUS, SONNET)), sorted((OPUS, SONNET, GEMINI)))
_PROVIDERS = {GEMINI: "vertex_ai"}
_ROUTE_OVERRIDES = (
    "aliases",
    "model_aliases",
    "model_group_alias",
    "config",
    "budget_fallbacks",
    "fallbacks",
    "default_fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "router_settings",
    "auto_rotate",
)


def _require(condition, code):
    if not condition:
        raise AdapterError(code)


def _nano(value, limit=_BUDGET_NANO):
    _require(
        type(value) in (int, str, Decimal) and _AMOUNT.fullmatch(str(value)),
        "live_amount",
    )
    numerator, denominator = Decimal(value).as_integer_ratio()
    nano, fraction = divmod(numerator * 10**9, denominator)
    _require(fraction == 0 and 0 <= nano <= limit, "live_amount")
    return nano


def _float_bound(count, total):
    """Nano bound for any binary64 summation tree of nonnegative exact costs.

    Each posted term is a few roundings from its exact nano cost and the tree
    has count - 1 additions, so (2 * count + 4) unit roundoffs of the total
    covers both. One extra nano absorbs the ceiling.
    """
    return math.ceil((2 * count + 4) * _UNIT_ROUNDOFF * total) + 1


def aggregate_nano(value, recorded, *, limit=_BUDGET_NANO, tolerant=False):
    """Check a cumulative counter, never a line price or a settlement.

    An async key counter can encode the binary64 sum of exact posted costs.
    Reproduce that serialization only from the bound, ordered receipts. Do
    not accept a tolerance, round a debit, or generalize to unknown spend.

    tolerant is only for a key whose proxy batches increments before adding
    them, which changes the binary64 summation order. It accepts a receipt
    prefix within the rounding bound of that prefix. The bound stays at most
    _MAX_FLOAT_BOUND_NANO, below half of the smallest nonzero cost (one
    cached Opus token, 200 nano), so it never hides or invents a debit.
    """
    try:
        return _nano(value, limit)
    except AdapterError:
        if (
            not callable(recorded)
            or type(value) not in (str, Decimal)
            or not re.fullmatch(
                r"[0-9]{1,10}(?:\.[0-9]{1,30})?(?:[eE][+-]?[0-9]{1,2})?", str(value)
            )
        ):
            raise
    total = 0
    count = 0
    encoded = 0.0
    matched = None
    near = None
    observed = Decimal(value) * 1_000_000_000
    for amount in recorded():
        _require(type(amount) is int and 0 <= amount <= limit, "live_amount")
        total += amount
        count += 1
        encoded += amount / 1_000_000_000
        if Decimal(str(encoded)) == Decimal(value):
            matched = total
        if tolerant:
            bound = _float_bound(count, total)
            _require(bound <= _MAX_FLOAT_BOUND_NANO, "live_amount")
            if abs(observed - total) <= bound:
                near = total
    if matched is None and tolerant:
        matched = near
    # A delayed prefix cannot clear holds. Reconciliation separately
    # requires every receipt and the full exact sum.
    _require(total <= limit and matched is not None, "live_amount")
    return matched


class _Connection(HTTPConnection):
    response_class = http._HTTPResponse

    def __init__(self, ip, deadline):
        super().__init__(ip, port=_PORT, timeout=http._remaining(deadline))
        self._ip = ip
        self._deadline = deadline
        self._timer = None

    def connect(self):
        # Connect the literal IPv4 address directly. create_connection() would
        # call getaddrinfo(), and a second address must never be tried.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(http._remaining(self._deadline))
            sock.connect((self._ip, _PORT))
            remaining = http._remaining(self._deadline)
            sock.settimeout(remaining)
            self._timer = Timer(remaining, http._interrupt, args=(sock,))
            self._timer.daemon = True
            self._timer.start()
        except BaseException:
            sock.close()
            raise
        self.sock = sock

    def stop_timer(self):
        # http.client may close its socket reference at getresponse() while
        # the response still owns the stream. Keep the watchdog through read.
        if self._timer is not None:
            self._timer.cancel()


class Client:
    """Connect only to the operator-supplied, pinned private Service IP."""

    _alias_pin = _ALIAS
    _cap = _BUDGET_NANO
    _lifetime = _MAX_KEY_LIFETIME
    _valid_until = 0
    _rpm = 6
    _tpm = 16384
    _tolerant = False
    _granted = frozenset()

    def __init__(self, service_ip: str, key: str, alias: str):
        try:
            address = IPv4Address(service_ip) if type(service_ip) is str else None
        except ValueError:
            address = None
        _require(
            address is not None
            and address.is_private
            and str(address) == service_ip
            and sha256(service_ip.encode("ascii")).hexdigest() == _SERVICE_IP_DIGEST,
            "live_service_ip",
        )
        _require(
            type(key) is str
            and _KEY.fullmatch(key)
            and not key.startswith(_PROVIDER_PREFIXES),
            "live_virtual_key",
        )
        _require(type(alias) is str and alias == self._alias_pin, "live_alias")
        self._ip = service_ip
        self._key = key
        self._alias = alias
        self._key_digest = sha256(key.encode("ascii")).hexdigest()

    @property
    def key_digest(self) -> str:
        return self._key_digest

    def serves(self, model: str) -> bool:
        """Whether the last verified key listed this model. Check before a hold."""
        return model in self._granted

    def _call(self, body=None, model=None):
        paid = body is not None
        deadline = monotonic() + (20 if paid else 10)
        headers = {
            "Authorization": "Bearer " + self._key,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if paid:
            headers["Content-Type"] = "application/json"
        try:
            with closing(_Connection(self._ip, deadline)) as conn:
                try:
                    conn.set_debuglevel(0)
                    conn.request(
                        "POST" if paid else "GET",
                        "/v1/chat/completions" if paid else "/key/info",
                        body=body,
                        headers=headers,
                    )
                    with closing(conn.getresponse()) as response:
                        raw = http._read(response)
                        amount = None
                        if paid:
                            for field in (
                                "x-litellm-attempted-retries",
                                "x-litellm-attempted-fallbacks",
                            ):
                                _require(
                                    http._header(response, field, "live_attempts")
                                    == "0",
                                    "live_attempts",
                                )

                            def header(name):
                                return http._header(
                                    response, "x-litellm-" + name, "direct_header"
                                )

                            _require(
                                header("model-group") == model
                                and header("model-name")
                                == MODEL_NAMES.get(
                                    model,
                                    "anthropic/" + model.removeprefix("woowtech-ai-"),
                                ),
                                "direct_model",
                            )
                            deployment = header("model-id")
                            _require(
                                type(deployment) is str and deployment.isascii(),
                                "direct_deployment",
                            )
                            dep = sha256(deployment.encode()).hexdigest()
                            _require(dep in DEPLOYMENTS[model], "direct_deployment")
                            amount = (
                                dep,
                                {
                                    f: header("response-cost" + f)
                                    for f in ("", "-original", "-input", "-output")
                                },
                            )
                finally:
                    conn.stop_timer()
            decoded = http._decode(raw)
            http._remaining(deadline)
            return decoded, amount
        except (OSError, HTTPException, http.Refused):
            raise AdapterError("live_transport") from None

    def check_key(self, recorded=None) -> int:
        """Verify the dedicated LiteLLM virtual key and return current spend in nano-USD."""
        self._granted = frozenset()
        data, _ = self._call()
        info = data.get("info")
        _require(
            type(info) is dict
            and data.get("key") == self.key_digest
            and info.get("key_alias") == self._alias,
            "live_key_identity",
        )
        models = info.get("models")
        _require(
            type(models) is list
            and all(type(model) is str for model in models)
            and sorted(models) in _KEY_MODELS
            and type(info.get("rpm_limit")) is int
            and info["rpm_limit"] == self._rpm
            and type(info.get("tpm_limit")) is int
            and info["tpm_limit"] == self._tpm
            and (info.get("blocked") is None or info["blocked"] is False)
            and info.get("budget_duration") is None
            and info.get("budget_reset_at") is None
            and all(not info.get(field) for field in _ROUTE_OVERRIDES)
            and (
                info.get("num_retries") is None
                or type(info["num_retries"]) is int
                and info["num_retries"] == 0
            )
            and _nano(info.get("max_budget"), self._cap) == self._cap,
            "live_key_scope",
        )
        expires = info.get("expires")
        _require(type(expires) is str and len(expires) <= 64, "live_key_expiry")
        try:
            expiration = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            remaining = (expiration - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            raise AdapterError("live_key_expiry") from None
        _require(
            60 < remaining <= self._lifetime
            and expiration.timestamp() >= self._valid_until,
            "live_key_expiry",
        )
        spend = aggregate_nano(
            info.get("spend"), recorded, limit=self._cap, tolerant=self._tolerant
        )
        self._granted = frozenset(models)
        return spend

    def complete(self, prepared: PreparedRequest) -> tuple[dict, ResponseEvidence]:
        _require(type(prepared) is PreparedRequest, "prepared_request")
        raw, (deployment, headers) = self._call(
            http._encode(prepared.payload()), prepared.model
        )
        cost = validate_cost(prepared.model, raw.get("usage"), headers)
        try:
            reply = validate_response(prepared, raw, cost)
        except AdapterError as refused:
            # LiteLLM already billed. If the billing half verifies, hand back
            # the receipt with the refusal so the dispatcher can record it.
            try:
                response_id, usage = verify_billing(prepared, raw, cost)
            except AdapterError:
                raise refused from None
            receipt = _receipt(prepared, response_id, usage, cost, deployment)
            raise BilledRefusal(str(refused), receipt) from None
        receipt = _receipt(prepared, reply["id"], reply["usage"], cost, deployment)
        return reply, receipt


def _receipt(prepared, response_id, usage, cost, deployment):
    return ResponseEvidence(
        request_id_sha256=sha256(response_id.encode("ascii")).hexdigest(),
        model=prepared.model,
        provider=_PROVIDERS.get(prepared.model, "anthropic"),
        deployment_id_sha256=deployment,
        input_tokens=usage["prompt_tokens"],
        output_tokens=usage["completion_tokens"],
        cost_nano=cost,
        non_billed=cost == 0,
        full_json=True,
        stream=False,
        retries=0,
        fallbacks=0,
    )


PILOT_ALIAS = "woow-token-plan-native-prod-lite-1217"
PILOT_LIMIT = 15_000_000_000
TIER_LIMIT = 50_000_000_000
GENERAL_LIMIT = 100_000_000_000


class PilotClient(Client):
    """Two Lite memberships. Pin expiry through checkout + 30 days and a recovery buffer."""

    _alias_pin = PILOT_ALIAS
    _cap = PILOT_LIMIT
    _lifetime = 35 * 86400

    def __init__(self, service_ip, key, close):
        _require(type(close) is int and 0 < close <= 2**32, "live_window")
        super().__init__(service_ip, key, PILOT_ALIAS)
        self._valid_until = close + 31 * 86400


class TierPilotClient(PilotClient):
    """One existing Lite and one choice of Lite, Pro or Max on the same key."""

    _cap = TIER_LIMIT


class GeneralClient(PilotClient):
    """Every eligible member on the same settled key and ledger.

    The bridge still dispatches one request at a time. Headroom keeps the
    proxy rate limits above that serial throughput: 120 requests and
    120 * MAX_CONTEXT tokens per minute. The key must cover checkout + 30 days
    and a recovery buffer from the reviewed close, and expire within 120 days.
    """

    _cap = GENERAL_LIMIT
    _rpm = 120
    _tpm = 120 * 8192
    _lifetime = 120 * 86400
    _tolerant = True


class GeneralRollbackClient(TierPilotClient):
    """Serve the Pro/Max pilot again. Only before general traffic needs tolerance."""
