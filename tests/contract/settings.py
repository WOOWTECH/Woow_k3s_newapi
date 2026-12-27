"""Flip one new-api option for a control test and put the *declared* value back.

Since the AI free trial was removed (PROD-ALIGN D7 PR-1) no test flips an
option: F02 (enable_free_model_pre_consume), the F05 ``default:[600,600]``
counter-example and F09 (GroupRatio.free) went with it, and F01/F07/F11/F12
only call :meth:`SettingsAdmin.live` (read-only). The flip stays for a future
control test on new-api-stg, which also backs the owner's live aimodels demo,
so a flip still fails closed:

* It refuses to flip (raises before any PUT) unless ``GET /api/option/``
  succeeded **and** the live value equals the value declared in
  ``deploy/settings.json`` + ``deploy/settings-stg.json`` (loaded with
  newapi_admin's own loader and compared with its ``same()``). A drifted stg,
  a renamed key or an unreadable option is never flipped.
* The restore writes the **declared** value (newapi_admin's ``wire()``), not
  whatever was observed, and re-reads it; a member flip (GroupRatio.free)
  starts from the declared object, never from ``{}``.
* Before the PUT it writes a 0600 restore note and prints the exact
  ``newapi_admin.py ... apply-settings`` command; if the restore fails the
  test fails loudly with that command. conftest.py runs ``verify-settings``
  at the end of any session that flipped something and fails the run on a
  non-zero exit.
* The run lock (conftest.py, a ConfigMap in new-api-stg) keeps two runs from
  saving each other's flipped value.

``/api/option/`` is RootAuth: this needs the separate settings PAT (root,
option:read+option:write), never the general admin PAT.
"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
SETTINGS_FILES = (os.path.join(REPO, "deploy", "settings.json"), os.path.join(REPO, "deploy", "settings-stg.json"))


def _admin_module():
    sys.path.insert(0, os.path.join(REPO, "scripts"))
    try:
        import newapi_admin  # noqa: PLC0415
    finally:
        sys.path.pop(0)
    return newapi_admin


NA = _admin_module()


def restore_command(base="http://127.0.0.1:<port-forward>"):
    files = " ".join(os.path.relpath(p, REPO) for p in SETTINGS_FILES)
    return (f"scripts/newapi_admin.py --base {base} --token-file <settings PAT file> --target stg "
            f"apply-settings {files} && scripts/newapi_admin.py --base {base} --token-file <settings PAT file> "
            f"verify-settings {files}")


class SettingsRefused(AssertionError):
    pass


class SettingsAdmin:
    def __init__(self, client, target=None, notify=None, note_dir=None):
        self.c = client
        self.target = target
        self.declared = NA.load_layers(list(SETTINGS_FILES))
        self.notify = notify or (lambda msg: print(msg, file=sys.__stderr__, flush=True))
        self.note_dir = note_dir or tempfile.gettempdir()
        self.flipped = []  # keys flipped this run (report)

    def _check_target(self):
        if self.target != "stg":
            raise SettingsRefused(f"settings target must be explicitly 'stg' (got {self.target!r}): refusing to write")
        base = getattr(self.c, "base", None)
        direct_target = NA.target_of(base)
        if direct_target == "prod":
            raise SettingsRefused("settings client points directly at production: refusing to write")
        if direct_target is not None and direct_target != self.target:
            raise SettingsRefused(f"settings client target {direct_target!r} does not match {self.target!r}")
        if direct_target is None:
            try:
                host = urllib.parse.urlsplit(base or "").hostname
                is_loopback = (host in ("localhost", "::1")
                               or (host is not None and ipaddress.ip_address(host).is_loopback))
            except ValueError:
                is_loopback = False
            if not is_loopback:
                raise SettingsRefused("settings client has an unknown non-loopback origin: refusing to write")

        try:
            r = self.c.get("/api/status")
            data = r.data
            address = data.get("server_address") if isinstance(data, dict) else None
            valid = r.status == 200 and r.success is True and isinstance(data, dict)
        except Exception as e:  # transport/client errors must fail closed
            raise SettingsRefused(f"GET /api/status failed ({type(e).__name__}): refusing to access options") from None
        if not valid:
            raise SettingsRefused("GET /api/status failed or returned an invalid response: refusing to access options")
        if NA.target_of(address) != self.target:
            raise SettingsRefused("GET /api/status does not identify the declared staging target: refusing to access options")

    # -- reads ---------------------------------------------------------- #
    def live(self):
        self._check_target()
        r = self.c.get("/api/option/")
        if r.status != 200 or r.success is not True or not isinstance(r.data, list):
            raise SettingsRefused(f"GET /api/option/ failed (HTTP {r.status}, code {r.code}): refusing to flip")
        out = {}
        for row in r.data:
            if isinstance(row, dict) and "key" in row:
                v = row.get("value")
                out[row["key"]] = v if isinstance(v, str) else json.dumps(v)
        return out

    def _check_declared(self, key):
        if key not in self.declared:
            raise SettingsRefused(f"{key} is not declared in deploy/settings*.json: refusing to flip it")
        live = self.live()
        if key not in live:
            raise SettingsRefused(f"{key} is not in GET /api/option/ (renamed?): refusing to flip")
        if not NA.same(self.declared[key], live[key]):
            raise SettingsRefused(
                f"{key} on stg already differs from deploy/settings*.json: refusing to flip. "
                f"Restore first: {restore_command()}")
        return self.declared[key]

    # -- writes --------------------------------------------------------- #
    def _put(self, key, value):
        self._check_target()
        r = self.c.put("/api/option/", {"key": key, "value": NA.wire(value)})
        if r.success is not True:
            raise AssertionError(f"PUT /api/option/ {key} failed (HTTP {r.status}, {r.message_key or r.code})")

    def _write_note(self, key, value):
        fd, path = tempfile.mkstemp(prefix="newapi-contract-restore-", suffix=".txt", dir=self.note_dir)
        with os.fdopen(fd, "w") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} flipped {key} on new-api-stg\n"
                    f"declared value: {NA.encode(value)}\nrestore: {restore_command()}\n")
        os.chmod(path, 0o600)
        return path

    def _restore(self, key, declared):
        try:
            self._put(key, declared)
            if not NA.same(declared, self.live().get(key, "")):
                raise AssertionError("read-back differs")
        except Exception as e:
            raise AssertionError(
                f"RESTORE FAILED for {key} on new-api-stg ({e}). Run now: {restore_command()}") from None

    @contextlib.contextmanager
    def _flip(self, key, new_value):
        declared = self._check_declared(key)
        self._check_target()
        note = self._write_note(key, declared)
        self.notify(f"\n[contract] flipping {key} on new-api-stg; restore note {note}\n"
                    f"[contract] if this run dies, restore with: {restore_command()}\n")
        self.flipped.append(key)
        try:
            self._put(key, new_value)
        except SettingsRefused:
            # The preflight proves no PUT was attempted; do not claim a flip or
            # run a restore PUT for a value we did not change.
            self.flipped.pop()
            os.unlink(note)
            raise
        except BaseException:
            # The request may have reached new-api even if its response failed.
            # Keep the note until a guarded restore proves the declared value.
            self._restore(key, declared)
            os.unlink(note)
            raise
        try:
            yield
        finally:
            self._restore(key, declared)
            os.unlink(note)

    def temporary(self, key, value):
        """Set ``key`` to ``value`` (a JSON value), then the declared value."""
        return self._flip(key, value)

    def temporary_json_member(self, key, member, value):
        """Set one member of an object option (declared object + member)."""
        base = self.declared.get(key)
        if not isinstance(base, dict) or not base:
            raise SettingsRefused(f"{key} is not a declared non-empty object: refusing to merge into it")
        new = dict(base)
        new[member] = value
        return self._flip(key, new)
