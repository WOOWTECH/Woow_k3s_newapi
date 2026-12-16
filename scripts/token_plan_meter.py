"""Read-only OpenRouter meter for token_plan_admission.Admission.run().

Construct one meter per logical attempt. The injected client provides
OpenRouter.key_info() and matches_key_label(). It must be bound to the same
dedicated inference credential as the adapter. No credential is passed here.

The independent authority exposes scope(binding_sha256) and
debit(binding_sha256, window_sha256, generation_sha256). Both are read-only.
Scope must attest a continuously exclusive, independently verified window,
including exclusion of earlier unresolved dispatches, credential sharing, or
other users of the credential. The same window must cover both key snapshots.
A label match and the advertised limit alone cannot attest this scope.

The debit source must look up an actual posted supplier debit by generation,
independently of the adapter's chat and generation metadata. None means no
posted row is visible yet. /key is aggregate evidence and cannot supply a
per-debit ID. An unavailable independent record leaves the hold unresolved.
Configure the admission lifetime cap at or below the verified key limit. Use
the same token_plan_admission module import as the admission caller.
"""

import re
import time
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock

from token_plan_admission import DebitEvidence, MeterReading

_DIGEST = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(r"sk-or-v1-[A-Za-z0-9]{3}\.\.\.[A-Za-z0-9]{3,4}")
_MAX_NANO = 2**63 - 1
_BYOK_COUNTERS = (
    "byok_usage",
    "byok_usage_daily",
    "byok_usage_weekly",
    "byok_usage_monthly",
)
_GET_BACKOFF = (1, 2, 4)


class MeterError(ValueError):
    """Fixed diagnostic code without labels, transport errors, or raw records."""


@dataclass(frozen=True)
class KeyScope:
    """Attestation obtained from the independently verified credential scope."""

    binding_sha256: str
    window_sha256: str
    hard_limit_nano: int
    dedicated: bool
    exclusive: bool
    no_byok: bool


@dataclass(frozen=True)
class PostedDebit:
    """Read-only projection of an authoritative, posted supplier billing row."""

    binding_sha256: str
    window_sha256: str
    generation_sha256: str
    debit_sha256: str
    amount_nano: int
    is_byok: bool


@dataclass(frozen=True)
class _Snapshot:
    used_nano: int
    remaining_nano: int


def _require(condition, reason):
    if not condition:
        raise MeterError(reason)


def _is_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _is_nano(value, *, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_NANO


def _nanodollars(value, reason):
    # OpenRouter's transport decodes JSON fractional amounts as Decimal.
    if type(value) is int:
        _require(_is_nano(value), reason)
        amount = value * 1_000_000_000
    else:
        _require(
            type(value) is Decimal
            and value.is_finite()
            and 0 <= value <= _MAX_NANO
            and value.as_tuple().exponent >= -64,
            reason,
        )
        numerator, denominator = value.as_integer_ratio()
        amount, remainder = divmod(numerator * 1_000_000_000, denominator)
        _require(remainder == 0, reason)
    _require(_is_nano(amount), reason)
    return amount


def _read(operation, *args, reason):
    try:
        return operation(*args)
    except Exception:  # noqa: BLE001 - injected readers may raise client-specific errors.
        raise MeterError(reason) from None


class OpenRouterMeter:
    """One execution's MeterReading and DebitEvidence callbacks for Admission."""

    def __init__(
        self,
        client,
        authority,
        *,
        binding_sha256,
        key_label,
        hard_limit_nano,
        sleep=time.sleep,
    ):
        _require(_is_digest(binding_sha256), "binding")
        _require(type(key_label) is str and _LABEL.fullmatch(key_label), "key_label")
        _require(_is_nano(hard_limit_nano, minimum=1), "key_limit")
        self._client = client
        self._authority = authority
        self._binding = binding_sha256
        self._label = key_label
        self._limit = hard_limit_nano
        self._sleep = sleep
        self._lock = Lock()
        self._started = False
        self._opening = None

    def _scope(self, expected=None):
        scope = _read(self._authority.scope, self._binding, reason="scope_unavailable")
        _require(
            type(scope) is KeyScope
            and scope.binding_sha256 == self._binding
            and _is_digest(scope.window_sha256)
            and _is_nano(scope.hard_limit_nano, minimum=1)
            and scope.hard_limit_nano == self._limit
            and scope.dedicated is True
            and scope.exclusive is True
            and scope.no_byok is True,
            "scope_unverified",
        )
        _require(expected is None or scope.window_sha256 == expected, "scope_changed")
        return scope.window_sha256

    def _snapshot(self):
        data = _read(self._client.key_info, reason="key_unavailable")
        _require(type(data) is dict and "error" not in data, "key_shape")
        _require(
            data.get("label") == self._label
            and _read(
                self._client.matches_key_label, self._label, reason="key_identity"
            )
            is True,
            "key_identity",
        )
        _require(
            data.get("is_management_key") is False
            and data.get("is_provisioning_key", False) is False
            and data.get("disabled", False) is False,
            "key_type",
        )
        _require("limit_reset" in data and data["limit_reset"] is None, "key_reset")
        _require(data.get("include_byok_in_limit") is False, "key_byok")
        for field in _BYOK_COUNTERS:
            _require(_nanodollars(data.get(field), "key_byok") == 0, "key_byok")
        limit = _nanodollars(data.get("limit"), "key_limit")
        _require(limit == self._limit, "key_limit")
        used = _nanodollars(data.get("usage"), "key_usage")
        remaining = _nanodollars(data.get("limit_remaining"), "key_remaining")
        _require(used + remaining == limit, "key_discrepancy")
        return _Snapshot(used, remaining)

    def before(self, binding_sha256) -> MeterReading:
        """Verify the scoped, funded key and capture the opening /key reading."""
        _require(
            _is_digest(binding_sha256) and binding_sha256 == self._binding, "binding"
        )
        with self._lock:
            _require(not self._started, "meter_used")
            self._started = True
            window = self._scope()
            snapshot = self._snapshot()
            _require(snapshot.remaining_nano > 0, "key_exhausted")
            self._scope(window)
            self._opening = (window, snapshot)
        return MeterReading(
            self._binding, snapshot.used_nano, dedicated=True, no_byok=True
        )

    def _posted(self, window, generation):
        record = _read(
            self._authority.debit,
            self._binding,
            window,
            generation,
            reason="debit_unavailable",
        )
        if record is None:
            return None
        _require(
            type(record) is PostedDebit
            and record.binding_sha256 == self._binding
            and record.window_sha256 == window
            and record.generation_sha256 == generation
            and _is_digest(record.debit_sha256)
            and record.debit_sha256 != generation
            and _is_nano(record.amount_nano, minimum=1)
            and record.is_byok is False,
            "debit_unverified",
        )
        return record

    def debit(self, binding_sha256, generation_sha256) -> DebitEvidence:
        """Confirm exact key deltas against a uniquely identified supplier debit."""
        _require(
            _is_digest(binding_sha256) and binding_sha256 == self._binding, "binding"
        )
        _require(_is_digest(generation_sha256), "generation")
        with self._lock:
            _require(self._opening is not None, "opening_required")
            window, before = self._opening
            # A failed or successful reconciliation cannot be replayed on this meter.
            self._opening = None

        seen_after = None
        seen_debit = None
        for delay in (*_GET_BACKOFF, None):
            self._scope(window)
            after = self._snapshot()
            used_delta = after.used_nano - before.used_nano
            remaining_delta = before.remaining_nano - after.remaining_nano
            _require(
                used_delta == remaining_delta and used_delta >= 0, "key_discrepancy"
            )
            _require(seen_after is None or seen_after == after, "meter_changed")
            if used_delta > 0:
                seen_after = after

            record = self._posted(window, generation_sha256)
            _require(seen_debit is None or seen_debit == record, "debit_changed")
            if record is not None:
                seen_debit = record
                _require(
                    record.amount_nano <= before.remaining_nano, "debit_discrepancy"
                )
                if used_delta > 0:
                    _require(used_delta == record.amount_nano, "debit_discrepancy")
                    self._scope(window)
                    return DebitEvidence(
                        self._binding,
                        generation_sha256,
                        record.debit_sha256,
                        used_delta,
                        after.used_nano,
                    )

            if delay is not None:
                _read(self._sleep, delay, reason="meter_wait_unconfirmed")

        raise MeterError("debit_pending" if seen_debit is not None else "debit_missing")
