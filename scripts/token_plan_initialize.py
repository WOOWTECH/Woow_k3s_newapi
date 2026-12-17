"""One-time, offline-from-traffic provisioning on an empty, fenced ledger volume.

The operator is responsible for volume identity, an independent binding scope,
and excluding all current or former users of this credential. The only supplier
call here is a read of the inference key status. Never use as an init container
that runs on service restart. Any interrupted provisioning needs human review.
"""

import os
import stat
import sys

import token_plan_service as service
from token_plan_admission import Admission, _opaque_digest
from token_plan_debits import IndependentDebits
from token_plan_http import OpenRouter
from token_plan_meter import OpenRouterMeter
from token_plan_runtime import _ExistingAdmission, credential_binding


def binding_digest(binding):
    return _opaque_digest(b"credential", binding)


class _StatusOnly(OpenRouter):
    def _request(self, method, path, body=None):
        if (method, path, body) != ("GET", "/key", None):
            raise ValueError
        return super()._request(method, path, body)


def _provision():
    config = service._settings()
    target = config["ledger_path"]
    directory = target.parent
    if directory.resolve(strict=True) != directory:
        raise ValueError
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or os.listdir(fd)
        ):
            raise ValueError
        key = config["openrouter_key"]
        binding = credential_binding(key)
        digest = binding_digest(binding)
        daily, total = config["daily_nano"], config["lifetime_nano"]
        authority = IndependentDebits(config["evidence_mount"], binding_sha256=digest)
        reading = OpenRouterMeter(
            _StatusOnly(key),
            authority,
            binding_sha256=digest,
            key_label=config["key_label"],
            hard_limit_nano=total,
        ).before(digest)
        if reading.total_nano != 0:
            raise ValueError

        # Reserve the single staging filename. Never truncate a prior attempt
        # and never automatically remove partial evidence on an error.
        name = ".initializing"
        stage = directory / name
        handle = os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd
        )
        try:
            os.fsync(fd)
            if not os.path.samestat(os.fstat(handle), stage.lstat()):
                raise ValueError
            registered = Admission(stage).register(
                binding, daily_nano=daily, lifetime_nano=total
            )
            if (
                registered != digest
                or _ExistingAdmission(stage, provisioning=True).verify_budget(
                    digest, daily, total
                )
                != 0
            ):
                raise ValueError
            if (
                os.listdir(fd) != [name]
                or not os.path.samestat(info, directory.lstat())
                or not os.path.samestat(os.fstat(handle), stage.lstat())
                or os.fstat(handle).st_nlink != 1
            ):
                raise ValueError
            os.fsync(handle)
            # Publish atomically, refusing an existing filename even after a race.
            os.link(
                name, target.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False
            )
            os.fsync(fd)
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(handle)
    finally:
        os.close(fd)


def main(args):
    if args != ["--initialize"]:
        print("Expected --initialize for a new, empty ledger only.", file=sys.stderr)
        return 2
    try:
        _provision()
    except Exception:  # noqa: BLE001 - redact protected data at the CLI boundary.
        print(
            "Provisioning stopped. Keep the volume offline and inspect it before reuse.",
            file=sys.stderr,
        )
        return 2
    print("New zero-use ledger verified. Service is still offline.")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main(sys.argv[1:]))
