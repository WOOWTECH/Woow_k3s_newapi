"""Offline first-start tests. All supplier data and SQLite files are synthetic."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_initialize as init
from token_plan_meter import KeyScope
from token_plan_runtime import _ExistingAdmission, credential_binding


class InitializeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("offline")))
        self.enterContext(
            patch("socket.getaddrinfo", side_effect=AssertionError("offline"))
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if log := os.environ.get("TP_TEST_MANIFEST"):
            with open(log, "a") as out:
                print(
                    "ledger test",
                    os.getpid(),
                    self.root,
                    "unittest auto cleanup",
                    file=out,
                )
        self.folder = self.root / "private"
        self.folder.mkdir(mode=0o700)
        self.folder.chmod(0o700)
        self.path = self.folder / "admission.sqlite3"
        self.key = "sk-or-v1-" + "Z" * 64
        self.label = self.key[:12] + "..." + self.key[-4:]
        self.max = 30_000_000
        self.config = {
            "ledger_path": self.path,
            "evidence_mount": self.root / "evidence",
            "key_label": self.label,
            "openrouter_key": self.key,
            "daily_nano": 10_000_000,
            "lifetime_nano": self.max,
        }
        self.settings = self.enterContext(
            patch.object(init.service, "_settings", return_value=self.config)
        )
        self.authority = self.enterContext(patch.object(init, "IndependentDebits"))
        self.binding = init.binding_digest(credential_binding(self.key))
        self.scope = KeyScope(self.binding, "a" * 64, self.max, True, True, True)
        self.authority.return_value.scope.return_value = self.scope
        self.info = {
            "label": self.label,
            "usage": 0,
            "limit": Decimal("0.03"),
            "limit_reset": None,
            "limit_remaining": Decimal("0.03"),
            "disabled": False,
            "is_management_key": False,
            "include_byok_in_limit": False,
            "byok_usage": 0,
            "byok_usage_daily": 0,
            "byok_usage_monthly": 0,
            "byok_usage_weekly": 0,
        }
        self.http = self.enterContext(
            patch.object(init.OpenRouter, "_request", return_value={"data": self.info})
        )

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stderr(output), redirect_stdout(output):
            status = init.main(list(args))
        self.assertNotIn(self.key, output.getvalue())
        self.assertNotIn(self.label, output.getvalue())
        self.assertNotIn(self.binding, output.getvalue())
        return status

    def test_explicit_first_start_and_runtime_reopen(self):
        self.assertEqual(self.invoke("--initialize"), 0)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_nlink, 1)
        self.http.assert_called_once_with("GET", "/key", None)
        self.authority.assert_called_once_with(
            self.config["evidence_mount"], binding_sha256=self.binding
        )
        self.assertEqual(self.authority.return_value.scope.call_count, 2)
        self.authority.return_value.debit.assert_not_called()
        self.assertEqual(
            _ExistingAdmission(self.path).verify_budget(
                self.binding, 10_000_000, self.max
            ),
            0,
        )
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("select count(*) from requests").fetchone(), (0,)
            )
            self.assertEqual(
                db.execute("select count(*) from bindings").fetchone(), (1,)
            )
        blob = self.path.read_bytes()
        self.assertNotIn(self.key.encode(), blob)
        self.assertNotIn(self.label.encode(), blob)
        self.assertEqual(self.invoke("--initialize"), 2)
        self.assertEqual(self.path.read_bytes(), blob)
        self.assertEqual(self.http.call_count, 1)

    def test_interrupted_publication_and_aliases_are_not_consumable(self):
        self.assertEqual(self.invoke("--initialize"), 0)
        marker = self.folder / ".initializing"
        os.link(self.path, marker)
        with self.assertRaises(ValueError):
            _ExistingAdmission(self.path)
        marker.unlink()
        marker.touch()
        with self.assertRaises(ValueError):
            _ExistingAdmission(self.path)
        marker.unlink()
        alias = self.folder / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises(ValueError):
            _ExistingAdmission(alias)

    def test_reject_unused_command_and_bad_mount(self):
        for args in ([], ["--check"], ["--serve"], ["--initialize", "--force"]):
            self.assertEqual(self.invoke(*args), 2)
        self.settings.assert_not_called()
        self.folder.chmod(0o750)
        self.assertEqual(self.invoke("--initialize"), 2)
        self.folder.chmod(0o700)
        link = self.root / "alias"
        link.symlink_to(self.folder)
        self.config["ledger_path"] = link / self.path.name
        self.assertEqual(self.invoke("--initialize"), 2)
        self.http.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_never_reuse_existing_or_incomplete_volume(self):
        for name in [
            self.path.name,
            "admission.sqlite3-wal",
            ".initializing",
            "ledger.old",
        ]:
            with self.subTest(name=name):
                existing = self.folder / name
                existing.write_bytes(b"retain")
                self.assertEqual(self.invoke("--initialize"), 2)
                self.assertEqual(existing.read_bytes(), b"retain")
                existing.unlink()
        self.path.symlink_to(self.root / "missing")
        self.assertEqual(self.invoke("--initialize"), 2)
        self.assertTrue(self.path.is_symlink())
        self.http.assert_not_called()

    def test_unverified_scope_and_supply_stop_before_creation(self):
        for field, value in {
            "limit": None,
            "limit_reset": "monthly",
            "disabled": True,
            "is_management_key": True,
            "byok_usage": 1,
            "label": "wrong",
            "include_byok_in_limit": True,
            "limit_remaining": 0,
        }.items():
            with self.subTest(field=field), patch.dict(self.info, {field: value}):
                self.assertEqual(self.invoke("--initialize"), 2)
        with patch.dict(
            self.info, usage=Decimal("0.01"), limit_remaining=Decimal("0.02")
        ):
            self.assertEqual(self.invoke("--initialize"), 2)
        self.authority.return_value.scope.side_effect = ValueError(self.key)
        self.assertEqual(self.invoke("--initialize"), 2)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_failure_never_publishes_incomplete_database(self):
        with patch.object(init.Admission, "register", side_effect=OSError(self.key)):
            self.assertEqual(self.invoke("--initialize"), 2)
        self.assertFalse(self.path.exists())
        self.assertTrue((self.folder / ".initializing").exists())
        self.assertEqual(self.invoke("--initialize"), 2)
        self.assertFalse(self.path.exists())

    def test_publish_cannot_overwrite_a_competing_writer(self):
        def race(*args, **kw):
            self.path.write_bytes(b"preserve")
            return 0

        with patch.object(init._ExistingAdmission, "verify_budget", side_effect=race):
            self.assertEqual(self.invoke("--initialize"), 2)
        self.assertEqual(self.path.read_bytes(), b"preserve")
