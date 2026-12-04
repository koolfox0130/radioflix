#!/usr/bin/env python3
"""Read only Docker mount metadata; never read recordings or job contents."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess


FORMAT = '{"Name":{{json .Name}},"State":{"Running":{{json .State.Running}}},"Mounts":{{json .Mounts}}}'
NAMES = ("rfriends3", "radioflix-backend", "radioflix-timefree-worker-1")
NATIVE = {
    "config": "/home/user/rfriends3/config",
    "reservations": "/home/user/rfriends3/rsv",
    "atjobs": "/var/spool/cron/atjobs",
    "atspool": "/var/spool/cron/atspool",
}
MEDIA_ROOT = "/home/user/smbdir/usr2"
CHECKS = (
    "containers_running", "rfriends_queue_bind_mounts_distinct",
    "radioflix_recording_bindings_read_only", "radioflix_native_reservations_read_only",
    "radioflix_timefree_bindings_read_only", "no_writable_alias_of_protected_data",
)


def mounts(container):
    result = {}
    rows = container.get("Mounts")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            return None
        target, source = row.get("Destination"), row.get("Source")
        mode = row.get("RW")
        if (not isinstance(target, str) or not target.startswith("/") or target in result
                or not isinstance(source, str) or not source.startswith("/") or type(mode) is not bool):
            return None
        result[target] = (row.get("Type"), Path(source).resolve(), mode)
    return result


def bind(mapping, target, *, writable):
    row = mapping.get(target)
    return row[1] if row and row[0] == "bind" and row[2] is writable and row[1] != Path("/") else None


def overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def evaluate(containers):
    result = dict.fromkeys(CHECKS, False)
    if not isinstance(containers, list) or len(containers) != len(NAMES):
        return result
    if not all(isinstance(row, dict) for row in containers):
        return result
    if tuple(row.get("Name") for row in containers) != tuple("/" + name for name in NAMES):
        return result
    result["containers_running"] = all(
        isinstance(row.get("State"), dict) and row["State"].get("Running") is True
        for row in containers
    )
    rfriends, backend, worker = (mounts(row) for row in containers)
    if rfriends is None or backend is None or worker is None:
        return result
    native = {key: bind(rfriends, target, writable=True) for key, target in NATIVE.items()}
    directories = list(native.values())
    result["rfriends_queue_bind_mounts_distinct"] = (
        all(x is not None for x in directories)
        and all(not overlap(a, b) for i, a in enumerate(directories) for b in directories[i + 1:])
    )
    media = bind(rfriends, MEDIA_ROOT, writable=True)
    recordings = bind(backend, "/recordings", writable=False)
    result["radioflix_recording_bindings_read_only"] = (
        media is not None and recordings == media / "radiko"
        and bind(worker, "/recordings", writable=False) == recordings
    )
    reserves = native["reservations"]
    result["radioflix_native_reservations_read_only"] = (
        reserves is not None and bind(backend, "/native-reservations", writable=False) == reserves
        and bind(worker, "/native-reservations", writable=False) == reserves
    )
    timefree = bind(backend, "/timefree", writable=False)
    result["radioflix_timefree_bindings_read_only"] = (
        media is not None and timefree == media / "radioflix-timefree"
        and bind(worker, "/timefree", writable=False) == timefree
        and bind(worker, "/native-timefree", writable=False) == media / "timefree"
    )

    # The exact expected targets alone do not exclude a second writable alias.
    # Compare both ancestors and descendants, including sources of named volumes.
    if media is not None and result["rfriends_queue_bind_mounts_distinct"]:
        protected = [media, *directories]
        result["no_writable_alias_of_protected_data"] = not any(
            overlap(source, path)
            for mapping in (backend, worker)
            for _, source, writable in mapping.values()
            if writable
            for path in protected
        )
    return result


def main():
    checks = dict.fromkeys(CHECKS, False)
    try:
        result = subprocess.run(
            ["docker", "container", "inspect", "--format", FORMAT, *NAMES],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
        checks = evaluate([json.loads(line) for line in result.stdout.splitlines()])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    for name, passed in checks.items():
        print(f"{name}: {'PASS' if passed else 'NEEDS ACTION'}")
    print("recordings_and_rfriends_backup_verified: false")
    print("active_recordings_checked: false")
    print("deployment_performed: false")
    print("deployment_authorized: false")
    return 0 if all(checks.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
