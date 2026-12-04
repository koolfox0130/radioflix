#!/usr/bin/env python3
"""Verify a saved or explicitly exported RadioFlix SQLite snapshot in scratch."""

from __future__ import annotations

import argparse
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time


BACKUP_NAME = re.compile(r"radioflix-reservations-pre-[a-z0-9-]+-(\d{8}_\d{6})\.sqlite3")
TABLES = ("reservations", "recording_jobs", "weekly_subscriptions")
MAX_BYTES = 128 * 1024 * 1024


def find_snapshot(directory: Path):
    snapshots = []
    for entry in directory.iterdir():
        match = BACKUP_NAME.fullmatch(entry.name)
        if not match:
            continue
        try:
            stamp = datetime.strptime(match[1], "%Y%m%d_%H%M%S")
        except ValueError:
            continue
        if stat.S_ISREG(entry.lstat().st_mode):
            snapshots.append((stamp, entry))
    if not snapshots:
        return None
    latest = max(stamp for stamp, _ in snapshots)
    matches = [entry for stamp, entry in snapshots if stamp == latest]
    return (latest, matches[0]) if len(matches) == 1 else None


def has_sidecar(path: Path) -> bool:
    return any(os.path.lexists(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm"))


def copy_snapshot(source: Path, restored: Path) -> bool:
    if has_sidecar(source):
        return False
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as original:
        before = os.fstat(original.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES:
            return False
        with restored.open("xb") as target:
            remaining = before.st_size
            while remaining:
                block = original.read(min(remaining, 1024 * 1024))
                if not block:
                    return False
                target.write(block)
                remaining -= len(block)
            if original.read(1):
                return False
        after = os.fstat(original.fileno())
        return ((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                and not has_sidecar(source))


def inspect_backup_copy(source: Path) -> tuple[bool, bool]:
    # Make a disposable copy outside the production Compose project.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="radioflix-backup-probe-") as work:
        restored = Path(work) / "restored.sqlite3"
        if not copy_snapshot(source, restored):
            return False, False
        deadline = time.monotonic() + 15
        with closing(sqlite3.connect(restored.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
                return False, False
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name IN (?,?,?)", TABLES
            )}
            return True, all(name in tables for name in TABLES)


def probe(directory: Path) -> tuple[str, bool, bool]:
    stamp = "UNKNOWN"
    try:
        found = find_snapshot(directory)
        if found is None:
            return stamp, False, False
        date, source = found
        stamp = date.strftime("%Y-%m-%d %H:%M:%S")
        return stamp, *inspect_backup_copy(source)
    except (OSError, sqlite3.Error, OverflowError):
        return stamp, False, False


CURRENT_MAX_BYTES = 32 * 1024 * 1024
DB_PATH = "/data/radioflix.sqlite3"
CURRENT_CONTAINERS = ("radioflix-backend", "radioflix-timefree-worker-1", "radioflix-rfriends-gateway-1")
CURRENT_SERVICES = ("backend", "timefree-worker", "rfriends-gateway")
GATES = {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0"}
JST = timezone(timedelta(hours=9))

# Executed inside the already-running backend, without a shell or a new
# container. SQLite handles live locking and WAL; immutable is only for copies.
SOURCE_CODE = r"""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import sys
import time

LIMIT = 32 * 1024 * 1024
deadline = time.monotonic() + 12
path = Path("/data/radioflix.sqlite3")
if not path.is_file() or path.is_symlink():
    raise SystemExit(2)
# Do not initialize WAL shared memory in production. mode=ro never updates
# the database; SQLite may still coordinate through an existing WAL index.
if os.path.lexists(f"{path}-wal") and not Path(f"{path}-shm").is_file():
    raise SystemExit(2)
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as source:
    source.execute("PRAGMA query_only=ON")
    source.execute("PRAGMA trusted_schema=OFF")
    page_size = source.execute("PRAGMA page_size").fetchone()[0]
    page_count = source.execute("PRAGMA page_count").fetchone()[0]
    if page_size <= 0 or not 0 < page_count * page_size <= LIMIT:
        raise SystemExit(2)
    def progress(status, remaining, total):
        if time.monotonic() >= deadline or total * page_size > LIMIT:
            raise TimeoutError()
    with closing(sqlite3.connect(":memory:")) as target:
        source.backup(target, pages=64, progress=progress, sleep=0.025)
        data = target.serialize()
        if not 0 < len(data) <= LIMIT:
            raise SystemExit(2)
        sys.stdout.buffer.write(data)
"""


def current_identity():
    """Return an internal fingerprint, never logged; reject any missing gate."""
    checked = subprocess.run(
        ["docker", "container", "inspect", *CURRENT_CONTAINERS],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
    )
    containers = json.loads(checked.stdout)
    if not isinstance(containers, list) or len(containers) != len(CURRENT_SERVICES):
        return None
    ids, projects, mounts = [], [], []
    for index, (container, service) in enumerate(zip(containers, CURRENT_SERVICES)):
        if not isinstance(container, dict):
            return None
        state, config = container.get("State"), container.get("Config")
        if not isinstance(state, dict) or not isinstance(config, dict):
            return None
        identifier, started = container.get("Id"), state.get("StartedAt")
        if (state.get("Running") is not True or state.get("Paused") is not False
                or state.get("Restarting") is not False or not isinstance(identifier, str)
                or re.fullmatch(r"[0-9a-f]{64}", identifier) is None
                or not isinstance(started, str) or not started):
            return None
        labels, raw_env = config.get("Labels"), config.get("Env")
        if not isinstance(labels, dict) or not isinstance(raw_env, list):
            return None
        project = labels.get("com.docker.compose.project")
        if not isinstance(project, str) or not project or labels.get("com.docker.compose.service") != service:
            return None
        ids.append((identifier, started))
        projects.append(project)
        env = {}
        expected = {"RFRIENDS_ENABLE_WRITES": "0"} if index == 2 else {**GATES, "RADIOFLIX_DB_PATH": DB_PATH}
        if index == 1:
            expected["RADIOFLIX_TIMEFREE_BOOT_MODE"] = "disabled"
        for entry in raw_env:
            if not isinstance(entry, str):
                return None
            key, _, value = entry.partition("=")
            if key in expected:
                if key in env:
                    return None
                env[key] = value
        if env != expected:
            return None
        if index < 2:
            points = container.get("Mounts")
            if not isinstance(points, list) or not all(isinstance(point, dict) for point in points):
                return None
            data = [point for point in points if point.get("Destination") == "/data"]
            if len(data) != 1:
                return None
            mount = data[0]
            volume, source = mount.get("Name"), mount.get("Source")
            if (mount.get("Type") != "volume" or mount.get("RW") is not (index == 0)
                    or not isinstance(volume, str) or not volume
                    or not isinstance(source, str) or not source.startswith("/")):
                return None
            mounts.append((volume, source))
    if len(set(projects)) != 1 or mounts[0] != mounts[1] or len({x[0] for x in ids}) != 3:
        return None
    return tuple(ids), projects[0], mounts[0]


def export_current(container_id: str, stdout) -> None:
    subprocess.run(
        ["docker", "exec", container_id, "python3", "-I", "-c", SOURCE_CODE],
        stdout=stdout, stderr=subprocess.DEVNULL, timeout=20, check=True,
    )


def create_current(directory: Path) -> tuple[str, str]:
    """Save a new, verified copy only; never replace an existing backup."""
    stage = "preflight"
    stamp = "NOT SAVED"
    pending = None
    try:
        directory = directory.resolve(strict=True)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            before = current_identity()
            if before is None or directory.is_relative_to(Path(before[2][1]).resolve()):
                return stage, stamp
            stage = "space"
            if any(shutil.disk_usage(path).free < (CURRENT_MAX_BYTES * 3) for path in (directory, Path("/tmp"))):
                return stage, stamp
            stage = "export"
            with tempfile.NamedTemporaryFile(mode="w+b", dir=directory, prefix=".radioflix-incomplete-", delete=False) as out:
                pending = Path(out.name)
                export_current(before[0][0][0], out)
                if not 0 < out.tell() <= CURRENT_MAX_BYTES:
                    return stage, stamp
                out.flush()
                os.fsync(out.fileno())
            stage = "scratch_restore"
            if inspect_backup_copy(pending) != (True, True):
                return stage, stamp
            stage = "preflight_changed"
            if current_identity() != before:
                return stage, stamp
            stage = "save"
            created = datetime.now(JST)
            destination = directory / f"radioflix-reservations-pre-ingress-{created:%Y%m%d_%H%M%S}.sqlite3"
            os.link(pending, destination, follow_symlinks=False)
            stamp = created.strftime("%Y-%m-%d %H:%M:%S JST")
            stage = "directory_sync"
            os.fsync(directory_fd)
            return "verified", stamp
        finally:
            os.close(directory_fd)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, OverflowError):
        return stage, stamp
    finally:
        if pending is not None:
            with suppress(OSError):
                pending.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-dir", required=True, type=Path)
    parser.add_argument("--create-current-backup", action="store_true",
                        help="save a new SQLite backup after checking live write gates and verifying a scratch copy")
    args = parser.parse_args(argv)
    if args.create_current_backup:
        stage, stamp = create_current(args.backup_dir)
        print(f"new_backup_timestamp: {stamp}")
        print(f"backup_stage: {stage}")
        print(f"current_reservation_backup_verified: {'PASS' if stage == 'verified' else 'NEEDS ACTION'}")
        print("recordings_and_rfriends_backup_verified: false")
        print("deployment_performed: false")
        print("deployment_authorized: false")
        return 0 if stage == "verified" else 2
    stamp, integrity, schema = probe(args.backup_dir)
    print(f"saved_backup_timestamp: {stamp}")
    print(f"scratch_restore_integrity: {'PASS' if integrity else 'NEEDS ACTION'}")
    print(f"scratch_reservation_tables: {'PASS' if schema else 'NEEDS ACTION'}")
    print("current_production_backup_verified: false")
    print("production_data_modified: false")
    return 0 if integrity and schema else 2


if __name__ == "__main__":
    raise SystemExit(main())
