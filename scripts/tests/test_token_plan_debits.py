"""Offline tests using synthetic collector records held entirely in memory."""

import errno
import json
import os
import stat
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import token_plan_debits as bridge
from token_plan_admission import DebitEvidence
from token_plan_meter import KeyScope, OpenRouterMeter, PostedDebit

BINDING = "a" * 64
WINDOW = "b" * 64
GENERATION = "c" * 64
DEBIT = "d" * 64
LIMIT = 30_000_000
AMOUNT = 3750
NOW = 1_800_000_000
MOUNT = "/collector/billing"
BINDING_DIR = f"{MOUNT}/{BINDING}"
SCOPE_PATH = f"{BINDING_DIR}/scope.json"
DEBIT_PATH = f"{BINDING_DIR}/{GENERATION}.json"


class MountFixture:
    """Stand in for Linux descriptor operations without creating files or mounts."""

    def __init__(self):
        self.nodes = {}
        for path in ("/", "/collector", MOUNT, BINDING_DIR):
            self.nodes[path] = SimpleNamespace(mode=stat.S_IFDIR, read_only=True)
        self.fds = {}
        self.next_fd = 100

    def put(self, path, data, **overrides):
        attributes = {
            "data": data,
            "mode": stat.S_IFREG,
            "links": 1,
            "read_only": True,
            "size": len(data),
        }
        self.nodes[path] = SimpleNamespace(**(attributes | overrides))

    def open(self, name, flags, *, dir_fd=None):
        if dir_fd is None:
            assert name == "/"
            path = name
        else:
            assert "/" not in name and name not in (".", "..")
            parent = self.fds[dir_fd].path
            path = parent.rstrip("/") + "/" + name
        assert flags & os.O_ACCMODE == os.O_RDONLY
        assert flags & os.O_NOFOLLOW and flags & os.O_CLOEXEC
        node = self.nodes.get(path)
        if node is None:
            raise FileNotFoundError(errno.ENOENT, "fixture path")
        if node.mode == stat.S_IFLNK:
            raise OSError(errno.ELOOP, "fixture path")
        if flags & os.O_DIRECTORY:
            if node.mode != stat.S_IFDIR:
                raise NotADirectoryError(errno.ENOTDIR, "fixture path")
        else:
            assert flags & os.O_NONBLOCK
        fd = self.next_fd
        self.next_fd += 1
        self.fds[fd] = SimpleNamespace(path=path, node=node, offset=0)
        return fd

    def close(self, fd):
        del self.fds[fd]

    def fstat(self, fd):
        node = self.fds[fd].node
        return SimpleNamespace(
            st_mode=node.mode,
            st_size=node.size,
            st_nlink=node.links,
            st_mtime_ns=1,
            st_ctime_ns=1,
        )

    def fstatvfs(self, fd):
        return SimpleNamespace(
            f_flag=os.ST_RDONLY if self.fds[fd].node.read_only else 0
        )

    def read(self, fd, size):
        assert 1 <= size <= 4097
        entry = self.fds[fd]
        chunk = entry.node.data[entry.offset : entry.offset + size]
        entry.offset += len(chunk)
        return chunk


class IndependentDebitsTests(unittest.TestCase):
    def setUp(self):
        self.fs = MountFixture()
        self.enterContext(
            patch.multiple(
                bridge.os,
                **{
                    name: getattr(self.fs, name)
                    for name in ("open", "close", "fstat", "fstatvfs", "read")
                },
            )
        )
        self.now = NOW
        self.scope_data = {
            "binding_sha256": BINDING,
            "window_sha256": WINDOW,
            "hard_limit_nano": LIMIT,
            "dedicated": True,
            "exclusive": True,
            "no_byok": True,
            "window_started_at": NOW - 100,
            "issued_at": NOW - 1,
            "expires_at": NOW + 20,
        }
        self.debit_data = {
            "binding_sha256": BINDING,
            "window_sha256": WINDOW,
            "generation_sha256": GENERATION,
            "debit_sha256": DEBIT,
            "amount_nano": AMOUNT,
            "is_byok": False,
            "posted_at": NOW - 2,
            "issued_at": NOW - 1,
            "expires_at": NOW + 20,
        }
        self.authority = self.make_authority()
        self.publish(SCOPE_PATH, self.scope_data)

    def tearDown(self):
        self.assertEqual(self.fs.fds, {})

    def make_authority(self):
        return bridge.IndependentDebits(
            MOUNT, binding_sha256=BINDING, clock=lambda: self.now
        )

    def publish(self, path, data, **changes):
        self.fs.put(path, json.dumps(data | changes).encode("utf-8"))

    def debit(self):
        return self.authority.debit(BINDING, WINDOW, GENERATION)

    def test_key_scope_and_posted_debit_use_the_exact_meter_types(self):
        self.assertEqual(
            self.authority.scope(BINDING),
            KeyScope(BINDING, WINDOW, LIMIT, True, True, True),
        )
        self.assertIsNone(self.debit())
        self.publish(DEBIT_PATH, self.debit_data)
        self.assertEqual(
            self.debit(), PostedDebit(BINDING, WINDOW, GENERATION, DEBIT, AMOUNT, False)
        )

    def test_binding_and_lookup_components_must_be_canonical_digests(self):
        for bad in (
            None,
            True,
            "../other",
            "A" * 64,
            "a" * 63,
            "a" * 64 + "\n",
            b"a" * 64,
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^invalid_binding$"
                ):
                    self.authority.scope(bad)
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^invalid_lookup$"
                ):
                    self.authority.debit(BINDING, WINDOW, bad)
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^invalid_lookup$"
                ):
                    self.authority.debit(BINDING, bad, GENERATION)
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^invalid_binding$"):
            self.authority.scope("f" * 64)
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^invalid_window$"):
            self.authority.debit(BINDING, "f" * 64, GENERATION)

    def test_mount_path_must_be_absolute_and_canonical(self):
        for path in (
            None,
            b"/collector",
            "",
            "/",
            "relative",
            "//a",
            "/a//b",
            "/a/./b",
            "/a/../b",
            "/a/",
            "/a\x00b",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(bridge.IndependentDebitError, "^invalid_mount$"),
            ):
                bridge.IndependentDebits(path, binding_sha256=BINDING)

    def test_missing_binding_or_scope_is_an_error(self):
        del self.fs.nodes[SCOPE_PATH]
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^missing_scope$"):
            self.debit()
        del self.fs.nodes[BINDING_DIR]
        with self.assertRaisesRegex(
            bridge.IndependentDebitError, "^evidence_unavailable$"
        ):
            self.debit()

    def test_symlinks_are_rejected_at_every_level(self):
        self.publish(DEBIT_PATH, self.debit_data)
        for path in ("/collector", MOUNT, BINDING_DIR, SCOPE_PATH, DEBIT_PATH):
            with self.subTest(path=path):
                original = self.fs.nodes[path].mode
                self.fs.nodes[path].mode = stat.S_IFLNK
                try:
                    with self.assertRaisesRegex(
                        bridge.IndependentDebitError, "^evidence_unavailable$"
                    ):
                        self.debit()
                finally:
                    self.fs.nodes[path].mode = original

    def test_writable_mount_or_nested_entry_is_rejected(self):
        self.publish(DEBIT_PATH, self.debit_data)
        for path in (MOUNT, BINDING_DIR, SCOPE_PATH, DEBIT_PATH):
            with self.subTest(path=path):
                self.fs.nodes[path].read_only = False
                try:
                    with self.assertRaisesRegex(
                        bridge.IndependentDebitError, "^writable_mount$"
                    ):
                        self.debit()
                finally:
                    self.fs.nodes[path].read_only = True

    def test_special_hardlinked_oversize_and_growing_files_fail(self):
        for data, overrides, error in (
            (b"{}", {"mode": stat.S_IFIFO}, "invalid_file"),
            (b"{}", {"mode": stat.S_IFDIR}, "invalid_file"),
            (b"{}", {"links": 2}, "invalid_file"),
            (b"", {}, "invalid_size"),
            (b" " * 4097, {}, "invalid_size"),
            (b" " * 9000, {"size": 10}, "file_changed"),
        ):
            with self.subTest(overrides=overrides, error=error):
                self.fs.put(SCOPE_PATH, data, **overrides)
                with self.assertRaisesRegex(bridge.IndependentDebitError, f"^{error}$"):
                    self.authority.scope(BINDING)

    def test_invalid_json_duplicate_keys_and_non_integer_numbers_fail(self):
        for data in (
            b"\xff",
            b"{} {}",
            b"[]",
            b'{"amount":true,"amount":false}',
            b'{"nested":{"x":1,"x":2}}',
            b'{"x":NaN}',
            b'{"x":1.0}',
            b'{"x":1e2}',
            b'{"x":9999999999999999999999999}',
            b"[" * 1500 + b"]" * 1500,
        ):
            with self.subTest(data=data[:32]):
                self.fs.put(DEBIT_PATH, data)
                with self.assertRaises(bridge.IndependentDebitError):
                    self.debit()
        self.fs.put(DEBIT_PATH, b'{"x":1,"x":2}')
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^duplicate_key$"):
            self.debit()

    def test_scope_fields_require_exact_types_and_attestations(self):
        for change in (
            {"extra": False},
            {"binding_sha256": "e" * 64},
            {"window_sha256": False},
            {"hard_limit_nano": True},
            {"hard_limit_nano": 0},
            {"hard_limit_nano": 2**63},
            {"dedicated": 1},
            {"exclusive": False},
            {"no_byok": "true"},
            {"window_started_at": NOW + 1},
        ):
            with self.subTest(change=change):
                self.publish(SCOPE_PATH, self.scope_data, **change)
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^invalid_scope$"
                ):
                    self.authority.scope(BINDING)
        self.publish(
            SCOPE_PATH,
            {
                key: value
                for key, value in self.scope_data.items()
                if key != "exclusive"
            },
        )
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^invalid_scope$"):
            self.authority.scope(BINDING)

    def test_expiry_is_strict_for_both_record_types(self):
        for path, record in (
            (SCOPE_PATH, self.scope_data),
            (DEBIT_PATH, self.debit_data),
        ):
            for change in (
                {"expires_at": NOW},
                {"issued_at": NOW + 1},
                {"issued_at": True},
                {"expires_at": str(NOW + 20)},
                {"expires_at": self.scope_data["issued_at"] + 61},
            ):
                with self.subTest(path=path, change=change):
                    self.publish(path, record, **change)
                    with self.assertRaisesRegex(
                        bridge.IndependentDebitError, "^invalid_freshness$"
                    ):
                        self.debit()
            self.publish(path, record)
        self.now = True
        with self.assertRaisesRegex(
            bridge.IndependentDebitError, "^invalid_freshness$"
        ):
            self.debit()

    def test_scope_can_expire_during_receipt_lookup(self):
        clock = Mock(side_effect=[NOW, self.scope_data["expires_at"]])
        self.authority = bridge.IndependentDebits(
            MOUNT, binding_sha256=BINDING, clock=clock
        )
        with self.assertRaisesRegex(
            bridge.IndependentDebitError, "^invalid_freshness$"
        ):
            self.debit()

    def test_scope_refresh_keeps_the_window_stable_and_rejects_rollback(self):
        expected = self.authority.scope(BINDING)
        self.now += 1
        refreshed = self.scope_data | {
            "issued_at": self.now,
            "expires_at": self.now + 20,
        }
        self.publish(SCOPE_PATH, refreshed)
        self.assertEqual(self.authority.scope(BINDING), expected)
        for change in (
            {"window_sha256": "f" * 64},
            {"window_started_at": NOW - 101},
            {"hard_limit_nano": LIMIT + 1},
            {"issued_at": NOW - 1},
        ):
            with self.subTest(change=change):
                self.publish(SCOPE_PATH, refreshed, **change)
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^window_changed$"
                ):
                    self.debit()

    def test_scope_refresh_cannot_bridge_a_gap_in_attestation(self):
        self.authority.scope(BINDING)
        self.now = self.scope_data["expires_at"] + 1
        self.publish(
            SCOPE_PATH, self.scope_data, issued_at=self.now, expires_at=self.now + 20
        )
        with self.assertRaisesRegex(bridge.IndependentDebitError, "^window_changed$"):
            self.debit()

    def test_receipt_lookup_io_error_is_neither_pending_nor_disclosed(self):
        def open_file(name, flags, *, dir_fd=None):
            if name == GENERATION + ".json":
                raise PermissionError(errno.EACCES, "fixture path")
            return self.fs.open(name, flags, dir_fd=dir_fd)

        with (
            patch.object(bridge.os, "open", side_effect=open_file),
            self.assertRaisesRegex(
                bridge.IndependentDebitError, "^evidence_unavailable$"
            ),
        ):
            self.debit()

    def test_receipt_must_match_binding_window_generation_and_posting(self):
        for change in (
            {"binding_sha256": "e" * 64},
            {"window_sha256": "e" * 64},
            {"generation_sha256": "e" * 64},
            {"debit_sha256": GENERATION},
            {"debit_sha256": "D" * 64},
            {"amount_nano": True},
            {"amount_nano": -1},
            {"amount_nano": LIMIT + 1},
            {"is_byok": 0},
            {"is_byok": True},
            {"posted_at": NOW - 101},
            {"posted_at": NOW - 50},
            {"posted_at": NOW},
            {"posted_at": True},
            {"total_cost": AMOUNT},
        ):
            with self.subTest(change=change):
                self.publish(DEBIT_PATH, self.debit_data, **change)
                with self.assertRaisesRegex(
                    bridge.IndependentDebitError, "^invalid_debit$"
                ):
                    self.debit()

    def test_meter_uses_collector_receipt_and_matching_key_deltas(self):
        self.publish(DEBIT_PATH, self.debit_data)
        label = "sk-or-v1-Ab1...xY9"  # Synthetic masked label.
        limit = Decimal(LIMIT).scaleb(-9)
        used = Decimal(AMOUNT).scaleb(-9)
        opening = {
            "label": label,
            "limit": limit,
            "limit_remaining": limit,
            "usage": 0,
            "is_management_key": False,
            "limit_reset": None,
            "include_byok_in_limit": False,
            "byok_usage": 0,
            "byok_usage_daily": 0,
            "byok_usage_weekly": 0,
            "byok_usage_monthly": 0,
        }
        client = Mock(spec=["key_info", "matches_key_label"])
        client.matches_key_label.return_value = True
        client.key_info.side_effect = [
            opening,
            opening | {"usage": used, "limit_remaining": limit - used},
        ]
        meter = OpenRouterMeter(
            client,
            self.authority,
            binding_sha256=BINDING,
            key_label=label,
            hard_limit_nano=LIMIT,
            sleep=Mock(),
        )
        self.assertEqual(meter.before(BINDING).total_nano, 0)
        self.assertEqual(
            meter.debit(BINDING, GENERATION),
            DebitEvidence(BINDING, GENERATION, DEBIT, AMOUNT, AMOUNT),
        )


if __name__ == "__main__":
    unittest.main()
