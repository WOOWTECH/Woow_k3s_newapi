"""Durable budget for one exclusive LiteLLM virtual key.

The operator supplies the key digest and verifies a zero starting balance
before creating the ledger in its private directory. Keep one ledger for
that key. Reconciliation requires a complete spend projection filtered to
the same key. This module stores evidence digests and accounting fields.
"""

import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from token_plan_direct_audit import ResponseEvidence, SpendEntry, reconcile_native_spend

_MODELS = frozenset(
    ("woowtech-ai-claude-opus-5-5", "woowtech-ai-claude-sonnet-5-5", "gemini-3.5-flash")
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_INTEGER = 2**63 - 1
_VERSION = 1

_SCHEMA = """
CREATE TABLE budget (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    key_digest TEXT NOT NULL,
    daily_nano INTEGER NOT NULL CHECK (daily_nano > 0),
    lifetime_nano INTEGER NOT NULL CHECK (lifetime_nano >= daily_nano)
);

CREATE TABLE requests (
    sequence INTEGER PRIMARY KEY,
    request_digest TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL,
    utc_day TEXT NOT NULL,
    reserve_nano INTEGER NOT NULL CHECK (reserve_nano > 0),
    response_digest TEXT UNIQUE,
    provider TEXT,
    deployment_digest TEXT,
    input_tokens INTEGER CHECK (input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens >= 0),
    cost_nano INTEGER CHECK (cost_nano BETWEEN 0 AND reserve_nano),
    cache_hit INTEGER CHECK (cache_hit = 0),
    reconciled INTEGER NOT NULL DEFAULT 0 CHECK (reconciled IN (0, 1)),
    CHECK (
        (response_digest IS NULL AND provider IS NULL AND deployment_digest IS NULL
         AND input_tokens IS NULL AND output_tokens IS NULL AND cost_nano IS NULL
         AND cache_hit IS NULL AND reconciled = 0)
        OR
        (response_digest IS NOT NULL AND provider IS NOT NULL
         AND deployment_digest IS NOT NULL AND input_tokens IS NOT NULL
         AND output_tokens IS NOT NULL AND cost_nano IS NOT NULL)
    )
);

CREATE UNIQUE INDEX one_pending ON requests ((1)) WHERE response_digest IS NULL;
"""

_TOTALS = """
SELECT count(*) AS requests, count(response_digest) AS verified,
       coalesce(sum(reconciled), 0) AS reconciled,
       coalesce(sum(cost_nano), 0) AS cost_nano,
       coalesce(sum(CASE WHEN reconciled = 0 THEN reserve_nano ELSE 0 END), 0)
           AS held_nano,
       coalesce(sum(CASE WHEN reconciled = 0 THEN reserve_nano ELSE cost_nano END), 0)
           AS lifetime_used_nano,
       coalesce(sum(CASE WHEN reconciled = 0 THEN reserve_nano
                         WHEN utc_day = ? THEN cost_nano ELSE 0 END), 0)
           AS daily_used_nano,
       max(utc_day) AS latest_day
FROM requests
"""


# Created in the same transaction as the rebind to the general profile. The
# requests table and its constraints stay unchanged for the earlier profiles.
_GENERAL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS general_holds (
        request_digest TEXT PRIMARY KEY,
        reserved_at INTEGER NOT NULL CHECK (reserved_at > 0)
    )""",
    """CREATE TABLE IF NOT EXISTS general_voids (
        request_digest TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        utc_day TEXT NOT NULL,
        reserve_nano INTEGER NOT NULL CHECK (reserve_nano > 0),
        reserved_at INTEGER NOT NULL CHECK (reserved_at > 0),
        voided_at INTEGER NOT NULL CHECK (voided_at >= reserved_at),
        posted_nano INTEGER NOT NULL CHECK (posted_nano >= 0)
    )""",
)

_TAIL = """
SELECT sequence, response_digest, model, provider, deployment_digest,
       input_tokens, output_tokens, cost_nano, utc_day
FROM requests WHERE reconciled = 0 AND response_digest IS NOT NULL
ORDER BY sequence
"""


class BudgetError(ValueError):
    """Invalid input or accounting state, with an identifier-free error code."""


def _require(condition, code):
    if not condition:
        raise BudgetError(code)


def _is_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _sqlite_int(value, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_INTEGER


def _binding(key_digest, daily_nano, lifetime_nano):
    _require(_is_digest(key_digest), "budget_key")
    _require(
        _sqlite_int(daily_nano, 1)
        and _sqlite_int(lifetime_nano, 1)
        and daily_nano <= lifetime_nano,
        "budget_limits",
    )
    return key_digest, daily_nano, lifetime_nano


def _request_digest(request_id):
    _require(type(request_id) is str and bool(request_id), "budget_request")
    try:
        encoded = request_id.encode("utf-8")
    except UnicodeEncodeError:
        raise BudgetError("budget_request") from None
    return sha256(encoded).hexdigest()


def _utc_day():
    return datetime.now(timezone.utc).date().isoformat()


def _now():
    return int(time.time())


def _file_identity(path):
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077 and info.st_nlink == 1,
        "budget_private_file",
    )
    return info.st_dev, info.st_ino


def _connect(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = EXTRA")
    except BaseException:
        conn.close()
        raise
    return conn


def _model_allowed(model):
    return type(model) is str and model in _MODELS


def _validate_response(response):
    _require(type(response) is ResponseEvidence, "budget_response")
    _require(_model_allowed(response.model), "budget_model")
    _require(
        _is_digest(response.request_id_sha256)
        and _is_digest(response.deployment_id_sha256)
        and type(response.provider) is str
        and bool(response.provider)
        and response.provider.isprintable()
        and response.provider == response.provider.strip()
        and "openrouter" not in response.provider.casefold().split("/"),
        "budget_response_route",
    )
    _require(
        _sqlite_int(response.input_tokens) and _sqlite_int(response.output_tokens),
        "budget_usage",
    )
    _require(
        _sqlite_int(response.cost_nano)
        and type(response.non_billed) is bool
        and response.non_billed == (response.cost_nano == 0),
        "budget_cost",
    )
    _require(
        response.full_json is True
        and response.stream is False
        and type(response.retries) is int
        and response.retries == 0
        and type(response.fallbacks) is int
        and response.fallbacks == 0
        and (response.cache_hit is None or response.cache_hit is False),
        "budget_transport",
    )


def _evidence(row):
    return ResponseEvidence(
        request_id_sha256=row["response_digest"],
        model=row["model"],
        provider=row["provider"],
        deployment_id_sha256=row["deployment_digest"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cost_nano=row["cost_nano"],
        non_billed=row["cost_nano"] == 0,
        full_json=True,
        stream=False,
        retries=0,
        fallbacks=0,
        cache_hit=None if row["cache_hit"] is None else False,
    )


class Budget:
    """A SQLite ledger with serialized writes across instances and processes."""

    def __init__(self, path, key_digest: str, daily_nano: int, lifetime_nano: int):
        self._binding = _binding(key_digest, daily_nano, lifetime_nano)
        self._path = Path(path).absolute()
        self._identity = _file_identity(self._path)
        with self._transaction() as conn:
            conn.execute("SELECT response_digest FROM requests LIMIT 0")

    @classmethod
    def create(cls, path, key_digest: str, daily_nano: int, lifetime_nano: int):
        """Create a new ledger exclusively after verifying the key's zero balance."""
        binding = _binding(key_digest, daily_nano, lifetime_nano)
        path = Path(path).absolute()
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        # Leave the file in place if initialization is interrupted. An
        # incomplete ledger must not be mistaken for a new zero balance.
        with closing(_connect(path)) as conn, conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            conn.execute("INSERT INTO budget VALUES (1, ?, ?, ?)", binding)
            conn.execute(f"PRAGMA user_version = {_VERSION}")
        return cls(path, key_digest, daily_nano, lifetime_nano)

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            _require(
                _file_identity(self._path) == self._identity, "budget_file_changed"
            )
            with closing(_connect(self._path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                _require(
                    conn.execute("PRAGMA user_version").fetchone()[0] == _VERSION,
                    "budget_schema",
                )
                row = conn.execute(
                    "SELECT key_digest, daily_nano, lifetime_nano "
                    "FROM budget WHERE singleton = 1"
                ).fetchone()
                _require(
                    row is not None and tuple(row) == self._binding, "budget_binding"
                )
                yield conn
        except (OSError, sqlite3.Error):
            raise BudgetError("budget_storage") from None

    def rebind_settled_pilot(self, new_limit, posted_nano, *, general=False):
        """Rebind one settled, nonempty ledger in place, preserving every request.

        general adds the hold-time and void tables in the same transaction.
        """
        from token_plan_direct_client import GENERAL_LIMIT, PILOT_LIMIT, TIER_LIMIT

        digest, day, total = self._binding
        _require(
            day == total
            and _sqlite_int(new_limit, 1)
            and (
                {total, new_limit} == {PILOT_LIMIT, TIER_LIMIT}
                or {total, new_limit} == {TIER_LIMIT, GENERAL_LIMIT}
            )
            and (general is False or new_limit == GENERAL_LIMIT)
            and _sqlite_int(posted_nano)
            and posted_nano <= min(total, new_limit),
            "budget_transition",
        )
        with self._transaction(write=True) as conn:
            state = self._report(conn)
            _require(
                0 < state["requests"] == state["verified"] == state["reconciled"]
                and state["held_nano"] == 0
                and posted_nano == state["cost_nano"] == state["lifetime_used_nano"],
                "budget_unsettled",
            )
            cursor = conn.execute(
                "UPDATE budget SET daily_nano=?, lifetime_nano=? "
                "WHERE singleton=1 AND key_digest=? AND daily_nano=? AND lifetime_nano=?",
                (new_limit, new_limit, digest, day, total),
            )
            _require(cursor.rowcount == 1, "budget_binding")
            if general:
                for statement in _GENERAL_SCHEMA:
                    conn.execute(statement)
        kind = GeneralBudget if general else Budget
        return kind(self._path, digest, new_limit, new_limit).report()

    def reserve(self, request_id: str, model: str, max_cost_nano: int) -> bool:
        """Persist a worst-case hold before dispatch. A request ID is single-use."""
        digest = _request_digest(request_id)
        _require(_model_allowed(model), "budget_model")
        _require(_sqlite_int(max_cost_nano, 1), "budget_hold")
        _, daily_nano, lifetime_nano = self._binding
        with self._transaction(write=True) as conn:
            row = conn.execute(
                "SELECT 1 FROM requests WHERE request_digest = ?", (digest,)
            ).fetchone()
            _require(row is None, "budget_duplicate_request")
            pending = conn.execute(
                "SELECT 1 FROM requests WHERE response_digest IS NULL"
            ).fetchone()
            _require(pending is None, "budget_pending")
            today = _utc_day()
            totals = conn.execute(_TOTALS, (today,)).fetchone()
            _require(
                totals["latest_day"] is None or today >= totals["latest_day"],
                "budget_clock",
            )
            _require(
                totals["daily_used_nano"] + max_cost_nano <= daily_nano, "budget_daily"
            )
            _require(
                totals["lifetime_used_nano"] + max_cost_nano <= lifetime_nano,
                "budget_lifetime",
            )
            conn.execute(
                """INSERT INTO requests (request_digest, model, utc_day, reserve_nano)
                   VALUES (?, ?, ?, ?)""",
                (digest, model, today, max_cost_nano),
            )
            self._held(conn, digest)
        return True

    def _held(self, conn, digest):
        """Record extra hold state inside the reserve transaction."""

    def _released(self, conn, digest):
        """Clear extra hold state inside the record transaction."""

    def record(self, request_id: str, response: ResponseEvidence) -> None:
        """Pin a verified response and retain its entire hold until reconciliation."""
        digest = _request_digest(request_id)
        _validate_response(response)
        with self._transaction(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM requests WHERE request_digest = ?", (digest,)
            ).fetchone()
            _require(
                row is not None
                and row["model"] == response.model
                and response.cost_nano <= row["reserve_nano"],
                "budget_reservation",
            )
            if row["response_digest"] is not None:
                _require(_evidence(row) == response, "budget_response_conflict")
                return
            existing = conn.execute(
                "SELECT 1 FROM requests WHERE response_digest = ?",
                (response.request_id_sha256,),
            ).fetchone()
            _require(existing is None, "budget_duplicate_response")
            conn.execute(
                """UPDATE requests
                   SET response_digest = ?, provider = ?, deployment_digest = ?,
                       input_tokens = ?, output_tokens = ?, cost_nano = ?, cache_hit = ?
                   WHERE sequence = ?""",
                (
                    response.request_id_sha256,
                    response.provider,
                    response.deployment_id_sha256,
                    response.input_tokens,
                    response.output_tokens,
                    response.cost_nano,
                    response.cache_hit,
                    row["sequence"],
                ),
            )
            self._released(conn, digest)

    def _report(self, conn) -> dict:
        today = _utc_day()
        totals = dict(conn.execute(_TOTALS, (today,)).fetchone())
        del totals["latest_day"]
        return {
            **totals,
            "pending": totals["requests"] - totals["verified"],
            "utc_day": today,
            "daily_nano": self._binding[1],
            "lifetime_nano": self._binding[2],
        }

    def report(self) -> dict:
        """Return aggregate state. Effective spend includes all outstanding holds."""
        with self._transaction() as conn:
            return self._report(conn)

    def ordered_costs(self) -> list[int]:
        """Return complete recorded costs in dispatch order."""
        with self._transaction() as conn:
            rows = conn.execute("SELECT cost_nano FROM requests ORDER BY sequence")
            amounts = [row[0] for row in rows]
            _require(None not in amounts, "budget_pending")
            return amounts

    def reconcile(self, spend_entries: list[SpendEntry], after_spend_usd: str) -> dict:
        """Release holds atomically after a match against the full key history."""
        _require(
            type(spend_entries) is list and type(after_spend_usd) is str,
            "budget_snapshot",
        )
        with self._transaction(write=True) as conn:
            rows = conn.execute("SELECT * FROM requests ORDER BY sequence").fetchall()
            _require(
                all(row["response_digest"] is not None for row in rows),
                "budget_pending",
            )
            audit = reconcile_native_spend(
                [_evidence(row) for row in rows],
                spend_entries,
                before_nano=0,
                after_spend_usd=after_spend_usd,
            )
            conn.execute("UPDATE requests SET reconciled = 1 WHERE reconciled = 0")
            return {**audit, **self._report(conn)}


class GeneralBudget(Budget):
    """The same ledger after the general rebind, with recoverable failed holds.

    A dispatch that fails after its hold leaves one pending request. Only a
    hold older than the proxy's batched posting delay can be released, and
    only when the key counter equals every verified cost, so the failed call
    was never posted. Reconciliation covers the unreconciled tail only. The
    full key counter still has to equal all verified costs.
    """

    def __init__(self, path, key_digest: str, daily_nano: int, lifetime_nano: int):
        super().__init__(path, key_digest, daily_nano, lifetime_nano)
        with self._transaction() as conn:
            conn.execute("SELECT request_digest FROM general_holds LIMIT 0")
            conn.execute("SELECT request_digest FROM general_voids LIMIT 0")

    def _held(self, conn, digest):
        conn.execute("INSERT INTO general_holds VALUES (?, ?)", (digest, _now()))

    def _released(self, conn, digest):
        conn.execute("DELETE FROM general_holds WHERE request_digest = ?", (digest,))

    def verified_costs(self) -> list[int]:
        """Recorded costs in dispatch order, without the one pending hold."""
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT cost_nano FROM requests "
                "WHERE response_digest IS NOT NULL ORDER BY sequence"
            )
            return [row[0] for row in rows]

    def settled_hold(self, settle_seconds: int) -> None:
        """Read-only gate before the counter check: one hold, old enough to void."""
        _require(_sqlite_int(settle_seconds, 1), "budget_void")
        now = _now()
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT request_digest FROM requests WHERE response_digest IS NULL"
            ).fetchall()
            _require(len(rows) == 1, "budget_no_pending")
            hold = conn.execute(
                "SELECT reserved_at FROM general_holds WHERE request_digest = ?",
                (rows[0]["request_digest"],),
            ).fetchone()
            _require(hold is not None, "budget_void")
            _require(now - hold["reserved_at"] >= settle_seconds, "budget_settling")

    def void_settled_hold(self, settle_seconds: int, posted_nano: int) -> dict:
        """Release the newest pending hold once the counter shows it was not posted."""
        _require(
            _sqlite_int(settle_seconds, 1) and _sqlite_int(posted_nano), "budget_void"
        )
        now = _now()
        with self._transaction(write=True) as conn:
            rows = conn.execute(
                "SELECT * FROM requests WHERE response_digest IS NULL"
            ).fetchall()
            last = conn.execute("SELECT max(sequence) FROM requests").fetchone()[0]
            _require(rows, "budget_no_pending")
            _require(len(rows) == 1 and rows[0]["sequence"] == last, "budget_void")
            (row,) = rows
            hold = conn.execute(
                "SELECT reserved_at FROM general_holds WHERE request_digest = ?",
                (row["request_digest"],),
            ).fetchone()
            _require(hold is not None, "budget_void")
            _require(now - hold["reserved_at"] >= settle_seconds, "budget_settling")
            verified = conn.execute(
                "SELECT coalesce(sum(cost_nano), 0) FROM requests "
                "WHERE response_digest IS NOT NULL"
            ).fetchone()[0]
            _require(posted_nano == verified, "budget_void_posted")
            conn.execute(
                "INSERT INTO general_voids VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row["request_digest"],
                    row["model"],
                    row["utc_day"],
                    row["reserve_nano"],
                    hold["reserved_at"],
                    now,
                    posted_nano,
                ),
            )
            conn.execute(
                "DELETE FROM general_holds WHERE request_digest = ?",
                (row["request_digest"],),
            )
            cursor = conn.execute(
                "DELETE FROM requests WHERE sequence = ? AND response_digest IS NULL",
                (row["sequence"],),
            )
            _require(cursor.rowcount == 1, "budget_void")
            return {"voided": 1, **self._report(conn)}

    def tail(self) -> dict:
        """Verified, unreconciled requests for the next spend-log match."""
        with self._transaction() as conn:
            rows = [dict(row) for row in conn.execute(_TAIL).fetchall()]
            return {"report": self._report(conn), "rows": rows}

    def reconcile_tail(
        self,
        spend_entries: list[SpendEntry],
        posted_nano: int,
        through_sequence: int,
        prefix_nano: int,
    ) -> dict:
        """Release the holds of unreconciled requests up to through_sequence.

        Earlier rows stay matched and later requests can still be in flight.
        prefix_nano must be the cost of every row up to through_sequence. The
        live key counter must equal one prefix total of the verified costs that
        covers at least those rows, so an unexplained debit still blocks.
        """
        _require(
            type(spend_entries) is list
            and _sqlite_int(posted_nano)
            and _sqlite_int(through_sequence)
            and _sqlite_int(prefix_nano),
            "budget_snapshot",
        )
        with self._transaction(write=True) as conn:
            rows = conn.execute("SELECT * FROM requests ORDER BY sequence").fetchall()
            upto = [row for row in rows if row["sequence"] <= through_sequence]
            later = rows[len(upto) :]
            _require(
                all(row["response_digest"] is not None for row in upto)
                and all(row["response_digest"] is not None for row in later[:-1]),
                "budget_pending",
            )
            _require(
                sum(row["cost_nano"] for row in upto) == prefix_nano, "budget_snapshot"
            )
            totals = {prefix_nano}
            running = prefix_nano
            for row in later:
                if row["response_digest"] is None:
                    break
                running += row["cost_nano"]
                totals.add(running)
            _require(posted_nano >= prefix_nano, "budget_counter_lagging")
            _require(posted_nano in totals, "budget_posted")
            tail = [row for row in upto if row["reconciled"] == 0]
            if not tail:
                _require(not spend_entries, "budget_snapshot")
                audit = {
                    "requests": 0,
                    "internal_nano": 0,
                    "unknown_stream_flag": 0,
                    "unknown_proxy_cache": 0,
                    "independent_supplier_posting": False,
                }
                return {**audit, "tail": 0, **self._report(conn)}
            audit = reconcile_native_spend(
                [_evidence(row) for row in tail],
                spend_entries,
                before_nano=0,
                after_nano=sum(row["cost_nano"] for row in tail),
            )
            cursor = conn.execute(
                "UPDATE requests SET reconciled = 1 "
                "WHERE reconciled = 0 AND sequence <= ?",
                (through_sequence,),
            )
            _require(cursor.rowcount == len(tail), "budget_snapshot")
            return {**audit, "tail": len(tail), **self._report(conn)}
