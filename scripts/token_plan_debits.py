"""Read #55 billing evidence from an authenticated collector's dedicated mount.

Instantiate once per OpenRouterMeter, with the same server-configured binding
digest and an absolute, symlink-free mount path. Import token_plan_meter from
the same infra/scripts location as the gateway's meter factory.

The collector publishes UTF-8 JSON by atomic replacement, using regular,
single-link files. Layout under the read-only mount:

  <binding_sha256>/scope.json
      All KeyScope fields plus window_started_at, issued_at, expires_at.
  <binding_sha256>/<generation_sha256>.json
      All PostedDebit fields plus posted_at, issued_at, expires_at.

Timestamps are integer Unix seconds. Evidence is valid from issuance through
(but excluding) expiration, for at most 60 seconds. Receipt expiration must
also be within 60 seconds of actual posting. Refresh the scope's issuance
and expiration before the old attestation expires, preserving the window
digest, start and limit for a continuously exclusive interval. Use a new
window digest after any break.
The collector must attest continuous exclusivity, including exclusion of
older unresolved dispatches, and publish only independently verified posted
billing rows with stable, unique debit IDs.

The deployment authenticates the collector and controls mount provenance
and write access. The read-only mount is the reader's trust boundary.
"""

import json
import os
import re
import stat
import time
from contextlib import ExitStack, contextmanager
from threading import Lock

from token_plan_meter import KeyScope, PostedDebit

_DIGEST = re.compile(r"[a-f0-9]{64}")
_MAX_INTEGER = 2**63 - 1
_MAX_BYTES = 4096
_MAX_AGE_SECONDS = 60
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
_SCOPE_FIELDS = frozenset(KeyScope.__dataclass_fields__)
_DEBIT_FIELDS = frozenset(PostedDebit.__dataclass_fields__)
_TIMESTAMPS = {"issued_at", "expires_at"}


class IndependentDebitError(ValueError):
    """Fixed error code with no filesystem paths or collector data."""


def _require(condition, code):
    if not condition:
        raise IndependentDebitError(code)


def _is_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _positive_integer(value):
    return type(value) is int and 1 <= value <= _MAX_INTEGER


def _now_seconds():
    return time.time_ns() // 1_000_000_000


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_key")
        result[key] = value
    return result


def _json_integer(text):
    _require(len(text) <= 19, "invalid_number")
    return int(text)


def _reject_number(_text):
    raise IndependentDebitError("invalid_number")


def _read_only(fd):
    _require(os.fstatvfs(fd).f_flag & os.ST_RDONLY, "writable_mount")


def _file_state(info):
    return info.st_size, info.st_nlink, info.st_mtime_ns, info.st_ctime_ns


def _read_record(directory, name, *, optional=False):
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        if optional:
            return None
        raise IndependentDebitError("missing_scope") from None

    try:
        _read_only(fd)
        before = os.fstat(fd)
        _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "invalid_file")
        _require(0 < before.st_size <= _MAX_BYTES, "invalid_size")
        data = bytearray()
        while len(data) <= _MAX_BYTES:
            chunk = os.read(fd, _MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        _require(
            len(data) == before.st_size
            and _file_state(before) == _file_state(os.fstat(fd)),
            "file_changed",
        )
    finally:
        os.close(fd)

    try:
        record = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_json_object,
            parse_int=_json_integer,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise IndependentDebitError("invalid_json") from None
    _require(type(record) is dict, "invalid_record")
    return record


def _require_fresh(record, now):
    issued = record["issued_at"]
    expires = record["expires_at"]
    _require(
        _positive_integer(now)
        and _positive_integer(issued)
        and _positive_integer(expires)
        and issued <= now < expires
        and expires - issued <= _MAX_AGE_SECONDS,
        "invalid_freshness",
    )


class IndependentDebits:
    """Provide one meter attempt's read-only scope and posted-debit lookups."""

    def __init__(self, mount, *, binding_sha256, clock=_now_seconds):
        try:
            path = os.fspath(mount)
        except TypeError:
            raise IndependentDebitError("invalid_mount") from None
        _require(type(path) is str and path.startswith("/"), "invalid_mount")
        self._parts = path.split("/")[1:]
        _require(
            all(
                part and part not in (".", "..") and "\x00" not in part
                for part in self._parts
            ),
            "invalid_mount",
        )
        _require(_is_digest(binding_sha256), "invalid_binding")
        _require(callable(clock), "invalid_clock")
        self._binding = binding_sha256
        self._clock = clock
        self._lock = Lock()
        self._window = None
        self._last_validity = None

    @contextmanager
    def _binding_dir(self):
        # Open each component relative to a pinned directory, without following links.
        with ExitStack() as stack:

            def open_directory(name, parent=None):
                fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
                stack.callback(os.close, fd)
                return fd

            try:
                directory = open_directory("/")
                for part in self._parts:
                    directory = open_directory(part, directory)
                _read_only(directory)
                directory = open_directory(self._binding, directory)
                _read_only(directory)
                yield directory
            except OSError:
                raise IndependentDebitError("evidence_unavailable") from None

    def _scope(self, directory):
        record = _read_record(directory, "scope.json")
        _require(
            record.keys() == _SCOPE_FIELDS | _TIMESTAMPS | {"window_started_at"},
            "invalid_scope",
        )
        _require_fresh(record, self._clock())
        start = record["window_started_at"]
        _require(
            record["binding_sha256"] == self._binding
            and _is_digest(record["window_sha256"])
            and _positive_integer(record["hard_limit_nano"])
            and record["dedicated"] is True
            and record["exclusive"] is True
            and record["no_byok"] is True
            and _positive_integer(start)
            and start <= record["issued_at"],
            "invalid_scope",
        )
        scope = KeyScope(**{name: record[name] for name in _SCOPE_FIELDS})
        window = (scope, start)
        issued = record["issued_at"]
        if self._last_validity is not None:
            previous_issue, previous_expiry = self._last_validity
            _require(
                self._window == window and previous_issue <= issued <= previous_expiry,
                "window_changed",
            )
        self._window = window
        self._last_validity = (issued, record["expires_at"])
        return scope, record

    def scope(self, binding_sha256):
        """Return the freshly attested window for the configured binding."""
        _require(
            _is_digest(binding_sha256) and binding_sha256 == self._binding,
            "invalid_binding",
        )
        with self._lock, self._binding_dir() as directory:
            scope, _ = self._scope(directory)
            return scope

    def debit(self, binding_sha256, window_sha256, generation_sha256):
        """Return a fresh verified receipt, or None for a missing receipt alone."""
        _require(
            _is_digest(binding_sha256) and binding_sha256 == self._binding,
            "invalid_binding",
        )
        _require(
            _is_digest(window_sha256) and _is_digest(generation_sha256),
            "invalid_lookup",
        )
        with self._lock, self._binding_dir() as directory:
            scope, attestation = self._scope(directory)
            _require(scope.window_sha256 == window_sha256, "invalid_window")
            record = _read_record(directory, generation_sha256 + ".json", optional=True)
            now = self._clock()
            _require_fresh(attestation, now)
            if record is None:
                return None
            _require(
                record.keys() == _DEBIT_FIELDS | _TIMESTAMPS | {"posted_at"},
                "invalid_debit",
            )
            _require_fresh(record, now)
            posted = record["posted_at"]
            _require(
                record["binding_sha256"] == self._binding
                and record["window_sha256"] == window_sha256
                and record["generation_sha256"] == generation_sha256
                and _is_digest(record["debit_sha256"])
                and record["debit_sha256"] != generation_sha256
                and _positive_integer(record["amount_nano"])
                and record["amount_nano"] <= scope.hard_limit_nano
                and record["is_byok"] is False
                and _positive_integer(posted)
                and attestation["window_started_at"] <= posted <= record["issued_at"]
                and record["expires_at"] - posted <= _MAX_AGE_SECONDS,
                "invalid_debit",
            )
            return PostedDebit(**{name: record[name] for name in _DEBIT_FIELDS})
