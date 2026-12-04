#!/usr/bin/env python3
"""Verify a saved RadioFlix SQLite snapshot by restoring only into scratch."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import stat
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


def probe(directory: Path) -> tuple[str, bool, bool]:
    stamp = "UNKNOWN"
    try:
        found = find_snapshot(directory)
        if found is None:
            return stamp, False, False
        date, source = found
        stamp = date.strftime("%Y-%m-%d %H:%M:%S")
        # Scratch is outside the production Compose project, not an app mount.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="radioflix-backup-probe-") as work:
            restored = Path(work) / "restored.sqlite3"
            if not copy_snapshot(source, restored):
                return stamp, False, False
            deadline = time.monotonic() + 15
            with closing(sqlite3.connect(restored.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
                    return stamp, False, False
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name IN (?,?,?)", TABLES
                )}
                return stamp, True, all(name in tables for name in TABLES)
    except (OSError, sqlite3.Error, OverflowError):
        return stamp, False, False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    stamp, integrity, schema = probe(args.backup_dir)
    print(f"saved_backup_timestamp: {stamp}")
    print(f"scratch_restore_integrity: {'PASS' if integrity else 'NEEDS ACTION'}")
    print(f"scratch_reservation_tables: {'PASS' if schema else 'NEEDS ACTION'}")
    print("current_production_backup_verified: false")
    print("production_data_modified: false")
    return 0 if integrity and schema else 2


if __name__ == "__main__":
    raise SystemExit(main())
