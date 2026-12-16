"""Durable supplier-budget caller for the private rc.44 OpenRouter adapter.

Give all workers one private local SQLite file. Register each dedicated
credential under a stable, opaque non-secret binding. Bind a fresh, high-entropy
logical request ID to each member operation and reuse that ID on replays.

The caller supplies a transport bound to that credential, a trusted endpoint
ID for the selected model, and an independent meter. The meter must
authenticate the binding and read authoritative supplier records, independently
of the chat reply and adapter's generation lookup. prepare_request() and the
meter are checked before a paid call. Reply delivery requires a committed
settlement matching the independent debit and cumulative meter delta.

All amounts are integer USD nanodollars. A new binding starts at verified zero
usage. Daily caps use UTC admission days. Unresolved holds count against the
permanent cap and every later daily allowance. One dispatch is active across
the entire ledger. A crash or uncertain database write can leave that dispatch
locked in place. Recovery requires external reconciliation and fencing the
original worker. This module has no automatic expiry or recovery operation.
The shared file must survive restarts. The deployment must keep the binding
stable for the same credential and prevent stale snapshot restore or replacement.
"""

import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256

if __package__:
    from . import token_plan_adapter as adapter
else:
    import token_plan_adapter as adapter

_DB_APPLICATION_ID = 0x54504144
_MAX_NANO = 2**63 - 1
_DAY_SECONDS = 86_400
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ENDPOINT = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_GENERATION = re.compile(r"gen-[A-Za-z0-9-]{1,124}")
_DECIMAL = re.compile(r"[0-9]{1,19}(?:\.[0-9]{1,64})?")
_SCHEMA = (
    """
    CREATE TABLE bindings (
        digest TEXT PRIMARY KEY NOT NULL,
        daily_nano INTEGER NOT NULL CHECK (daily_nano > 0),
        lifetime_nano INTEGER NOT NULL CHECK (lifetime_nano > 0),
        confirmed_nano INTEGER NOT NULL DEFAULT 0
            CHECK (confirmed_nano BETWEEN 0 AND lifetime_nano),
        latest_day INTEGER NOT NULL DEFAULT -1
    )
    """,
    """
    CREATE TABLE requests (
        digest TEXT PRIMARY KEY NOT NULL,
        binding TEXT NOT NULL REFERENCES bindings(digest),
        day INTEGER NOT NULL CHECK (day >= 0),
        held_nano INTEGER NOT NULL CHECK (held_nano > 0),
        state TEXT NOT NULL CHECK (
            state IN ('in_flight', 'settled', 'unknown', 'review_held', 'released')
        ),
        charged_nano INTEGER,
        generation TEXT UNIQUE,
        debit TEXT UNIQUE,
        reason TEXT,
        CHECK (
            (state = 'settled' AND charged_nano IS NOT NULL
             AND charged_nano BETWEEN 1 AND held_nano
             AND generation IS NOT NULL AND debit IS NOT NULL)
            OR (state <> 'settled' AND charged_nano IS NULL)
        )
    )
    """,
    "CREATE UNIQUE INDEX one_in_flight ON requests(state) WHERE state = 'in_flight'",
    "CREATE INDEX requests_binding_day ON requests(binding, day)",
)


class AdmissionError(ValueError):
    """Fixed error code. A denied admission does not call the adapter."""


@dataclass(frozen=True)
class MeterReading:
    """Authenticated aggregate reading for a dedicated, BYOK-disabled binding."""

    binding_sha256: str
    total_nano: int
    dedicated: bool
    no_byok: bool


@dataclass(frozen=True)
class DebitEvidence:
    """An authoritative debit independently looked up by generation digest."""

    binding_sha256: str
    generation_sha256: str
    debit_sha256: str
    amount_nano: int
    total_nano: int


@dataclass(frozen=True)
class Decision:
    state: str
    request_sha256: str
    reason: str | None = None
    generation_sha256: str | None = None
    charged_nano: int | None = None
    reply: dict | None = field(default=None, repr=False)


def _nano(value):
    return type(value) is int and 0 <= value <= _MAX_NANO


def _to_nano(value):
    if type(value) is str and _DECIMAL.fullmatch(value):
        value = Decimal(value)
    if (
        type(value) is not Decimal
        or not value.is_finite()
        or value.as_tuple().exponent < -64
    ):
        raise AdmissionError("invalid_amount")
    if not 0 <= value <= _MAX_NANO:
        raise AdmissionError("invalid_amount")
    numerator, denominator = value.as_integer_ratio()
    nano, remainder = divmod(numerator * 1_000_000_000, denominator)
    if remainder or not _nano(nano) or nano == 0:
        raise AdmissionError("invalid_amount")
    return nano


def _digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _opaque_digest(kind, value):
    if type(value) is str and value.isascii():
        value = value.encode("ascii")
    if type(value) is not bytes or not 16 <= len(value) <= 128:
        raise AdmissionError("invalid_identifier")
    return sha256(kind + b"\x00" + value).hexdigest()


class Admission:
    """One shared file-backed ledger. Use run() as the only paid entry point."""

    def __init__(self, path, *, clock=time.time):
        self._path = str(path)
        if self._path in ("", ":memory:"):
            raise AdmissionError("persistent_path_required")
        self._clock = clock
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            application = db.execute("PRAGMA application_id").fetchone()[0]
            if version == 0 and application == 0:
                if (
                    db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                    is not None
                ):
                    raise AdmissionError("unknown_schema")
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id = {_DB_APPLICATION_ID}")
                db.execute("PRAGMA user_version = 1")
            elif version != 1 or application != _DB_APPLICATION_ID:
                raise AdmissionError("unknown_schema")

    @contextmanager
    def _transaction(self):
        try:
            db = sqlite3.connect(self._path, isolation_level=None, timeout=5)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA synchronous = FULL")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.execute("COMMIT")
            finally:
                # Closing an open transaction rolls back any uncommitted writes.
                db.close()
        except sqlite3.Error:
            raise AdmissionError("ledger_unavailable") from None

    def _day(self):
        now = self._clock()
        if type(now) not in (int, float) or not 0 <= now < 253_402_300_800:
            raise AdmissionError("invalid_clock")
        return int(now) // _DAY_SECONDS

    def register(self, binding, *, daily_nano: int, lifetime_nano: int) -> str:
        """Configure immutable caps and return the binding's public digest."""
        digest = _opaque_digest(b"credential", binding)
        if not (
            _nano(daily_nano)
            and _nano(lifetime_nano)
            and daily_nano > 0
            and lifetime_nano > 0
        ):
            raise AdmissionError("invalid_caps")
        with self._transaction() as db:
            db.execute(
                """
                INSERT INTO bindings(digest, daily_nano, lifetime_nano) VALUES (?, ?, ?)
                ON CONFLICT(digest) DO NOTHING
                """,
                (digest, daily_nano, lifetime_nano),
            )
            row = self._binding(db, digest)
            if (row["daily_nano"], row["lifetime_nano"]) != (daily_nano, lifetime_nano):
                raise AdmissionError("caps_changed")
        return digest

    @staticmethod
    def _binding(db, digest):
        row = db.execute(
            "SELECT * FROM bindings WHERE digest = ?", (digest,)
        ).fetchone()
        if row is None:
            raise AdmissionError("binding_unregistered")
        return row

    @staticmethod
    def _check_available(db, request):
        if db.execute("SELECT 1 FROM requests WHERE digest = ?", (request,)).fetchone():
            raise AdmissionError("request_used")
        if db.execute("SELECT 1 FROM requests WHERE state = 'in_flight'").fetchone():
            raise AdmissionError("dispatch_in_flight")

    @staticmethod
    def _commitments(db, binding, day):
        return db.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN state = 'settled' AND day = ?
                                  THEN charged_nano END), 0) AS daily_spent_nano,
                COALESCE(SUM(CASE WHEN state IN ('unknown', 'review_held', 'in_flight')
                                  THEN held_nano END), 0) AS reserved_nano
            FROM requests WHERE binding = ?
            """,
            (day, binding),
        ).fetchone()

    def _reserve(self, binding, request, hold, before):
        denial = None
        with self._transaction() as db:
            row = self._binding(db, binding)
            self._check_available(db, request)
            day = self._day()
            if day < row["latest_day"]:
                raise AdmissionError("clock_rollback")
            db.execute(
                "UPDATE bindings SET latest_day = ? WHERE digest = ?", (day, binding)
            )
            commitments = self._commitments(db, binding, day)
            reserved = commitments["reserved_nano"]
            if before != row["confirmed_nano"]:
                denial = "meter_mismatch"
            elif hold > row["lifetime_nano"] - row["confirmed_nano"] - reserved:
                denial = "lifetime_cap"
            elif hold > row["daily_nano"] - commitments["daily_spent_nano"] - reserved:
                denial = "daily_cap"
            else:
                db.execute(
                    """
                    INSERT INTO requests(digest, binding, day, held_nano, state)
                    VALUES (?, ?, ?, ?, 'in_flight')
                    """,
                    (request, binding, day, hold),
                )
        if denial:
            raise AdmissionError(denial)
        return day

    @staticmethod
    def _open_meter(meter, binding):
        try:
            reading = meter.before(binding)
        except Exception:  # noqa: BLE001 - the injected independent meter can fail in client-specific ways.
            raise AdmissionError("meter_unavailable") from None
        if not (
            type(reading) is MeterReading
            and reading.binding_sha256 == binding
            and reading.dedicated is True
            and reading.no_byok is True
            and _nano(reading.total_nano)
        ):
            raise AdmissionError("meter_unverified")
        return reading.total_nano

    @staticmethod
    def _debit_meter(meter, binding, generation, before, cost):
        try:
            debit = meter.debit(binding, generation)
        except Exception:  # noqa: BLE001 - the injected independent meter can fail in client-specific ways.
            raise AdmissionError("debit_unavailable") from None
        if not (
            type(debit) is DebitEvidence
            and debit.binding_sha256 == binding
            and debit.generation_sha256 == generation
            and _digest(debit.debit_sha256)
            and _nano(debit.amount_nano)
            and _nano(debit.total_nano)
            and debit.amount_nano == cost
            and debit.total_nano == before + cost
        ):
            raise AdmissionError("debit_mismatch")
        return debit.debit_sha256

    @staticmethod
    def _adapter_cost(result, generation, model, hold):
        evidence = result.evidence
        reference = result.reply.get("id") if type(result.reply) is dict else None
        if not (
            type(reference) is str
            and _GENERATION.fullmatch(reference)
            and sha256(reference.encode("ascii")).hexdigest() == generation
            and result.reply.get("model") == model
            and result.reply.get("object") == "chat.completion"
            and evidence.get("model") == model
            and generation is not None
            and evidence.get("charge_state") == "verified_generation"
            and type(evidence.get("post_calls")) is int
            and evidence["post_calls"] == 1
            and type(evidence.get("provider_attempt_count")) is int
            and evidence["provider_attempt_count"] == 1
            and evidence.get("provider_attempt_verified") is True
            and evidence.get("no_byok") is True
            and evidence.get("complete_json") is True
            and evidence.get("complete_chat") is True
            and evidence.get("stream_requested") is False
            and evidence.get("provider_streamed") is False
            and (
                evidence.get("chat_metadata_streamed") is False
                or evidence.get("chat_metadata_streamed") is None
            )
        ):
            raise AdmissionError("adapter_evidence")
        costs = [
            _to_nano(evidence.get(k))
            for k in (
                "chat_cost_usd",
                "generation_cost_usd",
                "expected_cost_usd",
            )
        ]
        if not costs[0] == costs[1] == costs[2] <= hold:
            raise AdmissionError("adapter_amount")
        return costs[0]

    def _finish(
        self, request, state, reason, generation, debit=None, cost=None, reply=None
    ):
        with self._transaction() as db:
            row = db.execute(
                "SELECT binding, day, held_nano, state FROM requests WHERE digest = ?",
                (request,),
            ).fetchone()
            if row is None or row["state"] != "in_flight":
                raise AdmissionError("claim_not_active")

            if (
                generation is not None
                and db.execute(
                    "SELECT 1 FROM requests WHERE generation = ?",
                    (generation,),
                ).fetchone()
            ):
                generation, state, reason = None, "unknown", "generation_replay"
            if (
                debit is not None
                and db.execute(
                    "SELECT 1 FROM requests WHERE debit = ?",
                    (debit,),
                ).fetchone()
            ):
                debit, state, reason = None, "unknown", "debit_replay"
            if state == "settled":
                current_day = self._day()
                if current_day != row["day"]:
                    db.execute(
                        "UPDATE bindings SET latest_day = MAX(latest_day, ?) WHERE digest = ?",
                        (current_day, row["binding"]),
                    )
                    state, reason = "unknown", "clock_window_changed"
                else:
                    budget = self._binding(db, row["binding"])
                    if (
                        not 0
                        < cost
                        <= min(
                            row["held_nano"],
                            budget["lifetime_nano"] - budget["confirmed_nano"],
                        )
                    ):
                        raise AdmissionError("ledger_amount")
                    changed = db.execute(
                        "UPDATE bindings SET confirmed_nano = confirmed_nano + ? WHERE digest = ?",
                        (cost, row["binding"]),
                    )
                    if changed.rowcount != 1:
                        raise AdmissionError("ledger_write")
            if state != "settled":
                cost, reply = None, None
            changed = db.execute(
                """
                UPDATE requests SET state = ?, reason = ?, generation = ?, debit = ?, charged_nano = ?
                WHERE digest = ? AND state = 'in_flight'
                """,
                (state, reason, generation, debit, cost, request),
            )
            if changed.rowcount != 1:
                raise AdmissionError("ledger_write")
        return Decision(state, request, reason, generation, cost, reply)

    def run(
        self, binding, logical_id, body, client, *, endpoint_id: str, meter
    ) -> Decision:
        """Validate, reserve, invoke the one-shot adapter, and settle or retain the hold.

        meter.before(binding_sha256) returns MeterReading.
        meter.debit(binding_sha256, generation_sha256) returns DebitEvidence.
        The caller controls the trusted clock, client binding, and evidence provider.
        Duplicate or denied admissions raise AdmissionError before adapter dispatch.
        """
        prepared = adapter.prepare_request(body)
        if type(endpoint_id) is not str or not _ENDPOINT.fullmatch(endpoint_id):
            raise AdmissionError("endpoint_binding")
        binding = _opaque_digest(b"credential", binding)
        request = _opaque_digest(b"logical-request", logical_id)
        hold = _to_nano(prepared.max_cost_usd)
        with self._transaction() as db:
            self._binding(db, binding)
            self._check_available(db, request)
        before = self._open_meter(meter, binding)
        self._reserve(binding, request, hold, before)

        try:
            result = adapter.execute(prepared, client, endpoint_id=endpoint_id)
        except Exception:  # noqa: BLE001 - an unexpected adapter failure can follow a paid POST.
            return self._finish(request, "unknown", "dispatch_unconfirmed", None)

        generation = debit = None
        try:
            if type(result) is not adapter.Result or type(result.evidence) is not dict:
                raise AdmissionError("adapter_evidence")
            evidence = result.evidence
            observed = evidence.get("generation_id_sha256")
            if _digest(observed):
                generation = observed
            if (
                evidence.get("outcome") == "not_dispatched"
                and evidence.get("charge_state") == "not_dispatched"
                and type(evidence.get("post_calls")) is int
                and evidence["post_calls"] == 0
                and generation is None
                and result.reply is None
            ):
                return self._finish(request, "released", "pre_dispatch_refused", None)
            if evidence.get("outcome") == "review_required":
                return self._finish(
                    request, "review_held", "adapter_review", generation
                )
            if evidence.get("outcome") != "verified":
                return self._finish(
                    request, "unknown", "adapter_unconfirmed", generation
                )
            cost = self._adapter_cost(result, generation, prepared.model, hold)
            debit = self._debit_meter(meter, binding, generation, before, cost)
        except AdmissionError as error:
            return self._finish(request, "unknown", str(error), generation, debit)
        except Exception:  # noqa: BLE001 - an unexpected adapter failure can follow a paid POST.
            return self._finish(
                request, "unknown", "dispatch_unconfirmed", generation, debit
            )

        try:
            return self._finish(
                request, "settled", None, generation, debit, cost, result.reply
            )
        except AdmissionError:
            # A failed settlement transaction cannot release a reply or undo the original hold.
            return self._finish(
                request, "unknown", "settlement_unconfirmed", generation, debit
            )

    def lookup(self, logical_id) -> dict | None:
        """Return the persisted, text-free record for one logical request."""
        request = _opaque_digest(b"logical-request", logical_id)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM requests WHERE digest = ?", (request,)
            ).fetchone()
            return dict(row) if row is not None else None

    def budget(self, binding) -> dict:
        """Return the current cap and usage counters for the given binding."""
        digest = _opaque_digest(b"credential", binding)
        with self._transaction() as db:
            row = self._binding(db, digest)
            day = max(self._day(), row["latest_day"])
            commitments = self._commitments(db, digest, day)
            return {
                "day": day,
                "daily_nano": row["daily_nano"],
                "lifetime_nano": row["lifetime_nano"],
                "confirmed_nano": row["confirmed_nano"],
                **dict(commitments),
            }
