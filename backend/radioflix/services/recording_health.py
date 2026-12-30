"""Bounded, read-only diagnostics for ordinary RadioFlix-owned recordings.

Never confuse a reservation's elapsed marker with a valid media file.
No recorder calls, writes, automatic retry, or media content export.
"""
import json
import math
import os
import shutil
import stat
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from radioflix.schemas.reservations import Broadcast, JST
from radioflix.timefree.preflight import _parse_recording_name

AUDIO_EXTENSIONS = {".m4a", ".mp3", ".aac", ".wav"}
GRACE = timedelta(minutes=15)
LOOKBACK = timedelta(days=7)
MAX_ROWS = 20
MAX_ENTRIES = 20_000
MAX_DEPTH = 6
MAX_PROBES = 8
MAX_SECONDS = 30
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def scan(root_fd, deadline, budget=MAX_ENTRIES):
    """Index canonical names without following symlinks; incomplete -> unknown."""
    matches = []
    complete = True
    visited = 0

    def walk(fd, parts):
        nonlocal complete, visited
        if len(parts) > MAX_DEPTH:
            complete = False
            return
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    visited += 1
                    if visited > budget or time.monotonic() >= deadline:
                        complete = False
                        return
                    try:
                        if entry.is_symlink():
                            complete = False
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            child = os.open(entry.name, DIR_FLAGS, dir_fd=fd)
                            try:
                                walk(child, (*parts, entry.name))
                            finally:
                                os.close(child)
                            if visited > budget or time.monotonic() >= deadline:
                                return
                            continue
                        if Path(entry.name).suffix.lower() not in AUDIO_EXTENSIONS:
                            continue
                        info = entry.stat(follow_symlinks=False)
                        parsed = _parse_recording_name(entry.name)
                        if not stat.S_ISREG(info.st_mode) or parsed is None:
                            complete = False
                            continue
                        matches.append((parsed, (*parts, entry.name), identity(info)))
                    except OSError:
                        complete = False
        except OSError:
            complete = False

    walk(root_fd, ())
    return matches, complete


def open_candidate(root_fd, parts):
    """Resolve only already-enumerated components under the opened root."""
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    finally:
        os.close(fd)


def probe_duration(fd, timeout):
    """ffprobe metadata only, not a full decode/integrity certification."""
    executable = shutil.which("ffprobe")
    if executable is None:
        return None, "probe_unavailable"
    try:
        process = subprocess.run(
            [executable, "-v", "error", "-max_alloc", "16777216",
             "-protocol_whitelist", "file,pipe",
             "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,mp3,aac,wav",
             "-max_streams", "16", "-probesize", "1048576", "-analyzeduration", "3000000",
             "-show_entries", "stream=codec_type,duration:format=duration", "-of", "json",
             "-i", f"/proc/self/fd/{fd}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False, pass_fds=(fd,),
            env={"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent"},
        )
        if process.returncode or len(process.stdout) > 65536:
            return None, "probe_failed"
        metadata = json.loads(process.stdout)
        streams = [s for s in metadata.get("streams", []) if s.get("codec_type") == "audio"]
        if len(streams) != 1:
            return None, "audio_stream_unconfirmed"
        value = streams[0].get("duration")
        if value in (None, "N/A"):
            value = metadata.get("format", {}).get("duration")
        seconds = float(value)
        if not math.isfinite(seconds) or seconds <= 0 or seconds > 172800:
            return None, "duration_unconfirmed"
        return seconds, None
    except subprocess.TimeoutExpired:
        return None, "probe_timeout"
    except (OSError, ValueError, TypeError, AttributeError):
        return None, "probe_failed"


def evaluate_file(root_fd, candidate, expected, deadline, now, probe):
    _, parts, snapshot = candidate
    try:
        with os.fdopen(open_candidate(root_fd, parts), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or identity(info) != snapshot:
                return "unknown", "file_changed", None
            if now.timestamp() - info.st_mtime < 60:
                return "pending", "file_recently_updated", None
            if info.st_size == 0:
                return "failed", "empty_file", None
            remaining = deadline - time.monotonic()
            if remaining < 0.2:
                return "unknown", "probe_budget", None
            seconds, reason = probe(file.fileno(), min(3, remaining))
            if identity(os.fstat(file.fileno())) != snapshot:
                return "unknown", "file_changed", None
        # Detect replacement of the name after opening the old inode.
        fd = open_candidate(root_fd, parts)
        try:
            if identity(os.fstat(fd)) != snapshot:
                return "unknown", "file_changed", None
        finally:
            os.close(fd)
    except OSError:
        return "unknown", "file_unreadable", None
    if reason:
        return ("unknown" if reason == "probe_unavailable" else "review"), reason, None
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return "review", "duration_unconfirmed", None
    tolerance = max(5, min(60, expected * .05))
    if seconds < expected - tolerance:
        return "review", "short_duration", round(seconds, 2)
    return "healthy", "duration_metadata_ok", round(seconds, 2)


def report(rows, root, *, now=None, probe=probe_duration):
    now = now or datetime.now(JST)
    if now.utcoffset() is None:
        raise ValueError("timezone required")
    now = now.astimezone(JST)
    eligible = []
    invalid = 0
    for row in rows:
        if row.get("state") == "cancelled":
            continue
        try:
            b = Broadcast.model_validate(row["broadcast"])
            if not isinstance(row.get("id"), str):
                raise ValueError("missing reservation id")
        except (ValueError, KeyError, TypeError):
            invalid += 1
            continue
        if now - LOOKBACK <= b.ends_at <= now:
            eligible.append((b, row))
    eligible.sort(key=lambda v: v[0].ends_at, reverse=True)
    selected = eligible[:MAX_ROWS]
    deadline = time.monotonic() + MAX_SECONDS
    root_fd = None
    inventory, complete = [], False
    try:
        if selected:
            try:
                path = Path(root).absolute()
                if path != path.resolve(strict=True):
                    raise ValueError("unsafe recording root")
                root_fd = os.open(path, DIR_FLAGS)
                inventory, complete = scan(root_fd, deadline)
            except (OSError, ValueError):
                complete = False
        items = []
        probes = 0
        for b, row in selected:
            expected = (b.ends_at - b.starts_at).total_seconds()
            actual = None
            if now < b.ends_at + GRACE:
                state, reason = "pending", "finalization_grace"
            elif row.get("state") != "completed" or not any(
                    j.get("state") == "elapsed" for j in row.get("jobs", []) if isinstance(j, dict)):
                state, reason = "unknown", "reservation_completion_unconfirmed"
            else:
                exact = [entry for entry in inventory if entry[0] == (b.station, b.starts_at, b.ends_at)]
                overlap = [entry for entry in inventory if entry[0][0] == b.station
                           and entry[0][1] < b.ends_at and b.starts_at < entry[0][2]]
                if len(exact) > 1 or len(overlap) > 1:
                    state, reason = "review", "ambiguous_recordings"
                elif not complete or not inventory:
                    state, reason = "unknown", "inventory_incomplete_or_empty"
                elif not exact:
                    state, reason = ("review", "interval_mismatch") if overlap else ("missing", "not_found_in_inventory")
                elif probes >= MAX_PROBES or time.monotonic() >= deadline:
                    state, reason = "unknown", "probe_budget"
                else:
                    probes += 1
                    state, reason, actual = evaluate_file(root_fd, exact[0], expected, deadline, now, probe)
            items.append({"reservation_id": row["id"], "title": b.title, "station": b.station,
                          "starts_at": b.starts_at.isoformat(), "ends_at": b.ends_at.isoformat(),
                          "expected_seconds": expected, "actual_seconds": actual,
                          "status": state, "reason": reason})
        counts = {status: sum(i["status"] == status for i in items)
                  for status in ("healthy", "review", "failed", "missing", "unknown", "pending")}
        return {"as_of": now.isoformat(), "scope": "radioflix_owned_normal_reservations",
                "lookback_days": LOOKBACK.days, "inventory_complete": complete,
                "truncated": len(eligible) > len(selected), "invalid_reservations": invalid,
                "counts": counts, "items": items}
    finally:
        if root_fd is not None:
            os.close(root_fd)
