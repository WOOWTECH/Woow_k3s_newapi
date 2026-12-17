"""Compose the private #55 gateway with its real OpenRouter HTTPS transport.

Provision a dedicated, exclusive OpenRouter inference credential and a private,
durable SQLite ledger separately. Register credential_binding(openrouter_key)
with Admission.register using the intended daily and lifetime USD nanodollar
caps. Give the authority the binding digest returned by register. Keep this
file in place across restarts and fence all other writers and credential users.

Supply an independently authenticated, read-only authority with bounded
scope(binding_sha256) and debit(binding_sha256, window_sha256, generation_sha256)
calls returning the meter's KeyScope and PostedDebit types. The integration
owns authority authentication, timeout, and verification of billing provenance
and of a continuously exclusive window. A debit may be absent until posted.

make_server performs read-only supplier key preflight, then binds and returns
a single-worker HTTPServer. The caller owns serving and closing the server.
Deploy behind the private edge with its request-ID overwrite, a raw header
limit and an absolute request deadline. The relay authenticates over the
private listener using a separate channel token. Put the #55 scripts beside
this module or on PYTHONPATH.
"""

import os
import re
import socket
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from http.server import HTTPServer
from ipaddress import ip_address
from pathlib import Path
from socketserver import TCPServer

import token_plan_admission as admission
from token_plan_debits import IndependentDebits
from token_plan_gateway import make_handler
from token_plan_http import OpenRouter, request_deadline
from token_plan_meter import OpenRouterMeter

_KEY = re.compile(r"[A-Za-z0-9._~-]{1,256}")
_BINDING_DOMAIN = b"woow-token-plan/openrouter-credential/v1\x00"
_MAX_NANO = 2**63 - 1


class GatewayRuntimeError(ValueError):
    """A fixed startup error code safe for operator diagnostics."""


def credential_binding(openrouter_key):
    """Derive the stable local binding input for Admission.register."""
    if type(openrouter_key) is not str or not _KEY.fullmatch(openrouter_key):
        raise GatewayRuntimeError("invalid_credential")
    return sha256(_BINDING_DOMAIN + openrouter_key.encode("ascii")).hexdigest()


class _ExistingAdmission(admission.Admission):
    """Run #55 admission against an existing schema opened without CREATE."""

    def __init__(self, path, *, provisioning=False):
        requested = Path(path)
        path = requested.resolve(strict=True)
        if (
            requested.is_symlink()
            or not path.is_file()
            or path.stat().st_nlink != 1
            or (provisioning and path.name != ".initializing")
            or (not provisioning and os.path.lexists(path.parent / ".initializing"))
        ):
            raise GatewayRuntimeError("ledger_unavailable")
        self._uri = path.as_uri() + "?mode=rw"
        super().__init__(path)

    @contextmanager
    def _transaction(self):
        try:
            with closing(
                sqlite3.connect(self._uri, uri=True, isolation_level=None, timeout=5)
            ) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA synchronous = FULL")
                db.execute("BEGIN IMMEDIATE")
                if (
                    db.execute("PRAGMA application_id").fetchone()[0]
                    != admission._DB_APPLICATION_ID
                    or db.execute("PRAGMA user_version").fetchone()[0] != 1
                ):
                    raise admission.AdmissionError("unknown_schema")
                yield db
                db.execute("COMMIT")
        except sqlite3.Error:
            raise admission.AdmissionError("ledger_unavailable") from None

    @staticmethod
    def _require_no_holds(db):
        if db.execute(
            "SELECT 1 FROM requests "
            "WHERE state IN ('in_flight', 'unknown', 'review_held') LIMIT 1"
        ).fetchone():
            raise admission.AdmissionError("unresolved_dispatch")

    @staticmethod
    def _check_available(db, request):
        admission.Admission._check_available(db, request)
        _ExistingAdmission._require_no_holds(db)

    def verify_budget(self, binding_sha256, daily_nano, lifetime_nano):
        with self._transaction() as db:
            row = self._binding(db, binding_sha256)
            if (row["daily_nano"], row["lifetime_nano"]) != (daily_nano, lifetime_nano):
                raise admission.AdmissionError("caps_mismatch")
            self._require_no_holds(db)
            confirmed_nano = row["confirmed_nano"]
            settled_nano, latest_day = db.execute(
                "SELECT COALESCE(SUM(charged_nano), 0), MAX(day) FROM requests "
                "WHERE binding = ?",
                (binding_sha256,),
            ).fetchone()
            if (
                settled_nano != confirmed_nano
                or (latest_day is not None and latest_day > row["latest_day"])
                or row["latest_day"] > self._day()
            ):
                raise admission.AdmissionError("ledger_history_mismatch")
            return confirmed_nano


class _PrivateHTTPServer(HTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind resolves hostnames. The listener uses a numeric IP.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        # Set the context only for this accepted socket, including header reads.
        with request_deadline(32):
            super().process_request(request, client_address)

    def handle_error(self, request, client_address):
        # The default traceback can include raw connection or exception details.
        pass


class _PrivateHTTPServerV6(_PrivateHTTPServer):
    address_family = socket.AF_INET6


def make_server(
    *,
    listen_address,
    trusted_peer_ip,
    channel_token,
    endpoint_ids,
    openrouter_key,
    key_label,
    authority=None,
    evidence_mount=None,
    ledger_path,
    daily_nano,
    lifetime_nano,
):
    """Return a bound HTTPServer after verifying ledger and supplier evidence.

    listen_address is a (literal IP, port) pair and trusted_peer_ip is the
    relay's literal socket source IP. endpoint_ids maps all three #55 models to
    their pinned OpenRouter endpoint IDs. lifetime_nano must also equal the
    independently verified OpenRouter hard limit. Requests use a fresh meter.
    Supply exactly one authenticated authority or its read-only evidence_mount.
    A held dispatch fences further paid calls until external reconciliation.
    """
    binding = credential_binding(openrouter_key)
    # Use the same digest namespace as Admission.register.
    binding_sha256 = admission._opaque_digest(b"credential", binding)
    try:
        host, port = listen_address
        listen_ip = ip_address(host)
        peer_ip = ip_address(trusted_peer_ip)
        if (
            type(host) is not str
            or type(trusted_peer_ip) is not str
            or listen_ip.version != peer_ip.version
            or type(port) is not int
            or not 0 <= port <= 65535
            or not all(
                type(cap) is int and 0 < cap <= _MAX_NANO
                for cap in (daily_nano, lifetime_nano)
            )
            or daily_nano > lifetime_nano
            or peer_ip.is_unspecified
            or peer_ip.is_multicast
            or "%" in trusted_peer_ip
            or "%" in host
            or channel_token == openrouter_key
            or (authority is None) == (evidence_mount is None)
            or (
                authority is not None
                and (
                    not callable(getattr(authority, "scope", None))
                    or not callable(getattr(authority, "debit", None))
                )
            )
        ):
            raise ValueError
        client = OpenRouter(openrouter_key)

    except Exception:  # noqa: BLE001 - redact external errors at the service boundary.
        raise GatewayRuntimeError("invalid_configuration") from None

    def meter_factory():
        return OpenRouterMeter(
            client,
            authority
            if evidence_mount is None
            else IndependentDebits(evidence_mount, binding_sha256=binding_sha256),
            binding_sha256=binding_sha256,
            key_label=key_label,
            hard_limit_nano=lifetime_nano,
        )

    try:
        ledger = _ExistingAdmission(ledger_path)
        confirmed_nano = ledger.verify_budget(binding_sha256, daily_nano, lifetime_nano)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise GatewayRuntimeError("ledger_preflight_failed") from None

    try:
        handler = make_handler(
            ledger=ledger,
            client=client,
            meter_factory=meter_factory,
            binding=binding,
            endpoint_ids=endpoint_ids,
            channel_token=channel_token,
            trusted_peer=lambda address: ip_address(address[0]) == peer_ip,
        )
        preflight_meter = meter_factory()
    except Exception:  # noqa: BLE001 - redact external errors at the service boundary.
        raise GatewayRuntimeError("invalid_configuration") from None

    try:
        reading = preflight_meter.before(binding_sha256)
        current_nano = ledger.verify_budget(binding_sha256, daily_nano, lifetime_nano)
        if not current_nano == confirmed_nano == reading.total_nano:
            raise ValueError
    except Exception:  # noqa: BLE001 - redact external errors at the service boundary.
        raise GatewayRuntimeError("key_preflight_failed") from None

    server_class = (
        _PrivateHTTPServerV6 if listen_ip.version == 6 else _PrivateHTTPServer
    )
    try:
        return server_class((str(listen_ip), port), handler)
    except OSError:
        raise GatewayRuntimeError("listener_unavailable") from None
