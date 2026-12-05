#!/usr/bin/env python3
"""Read-only before/after witness; not the protected NAS audit or a cutover gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess


NAMES = ("radioflix-timefree-worker-1", "radioflix-rfriends-gateway-1", "rfriends3", "cloudflared")
FORMAT = (
    '{"name":{{json .Name}},"id":{{json .Id}},"image":{{json .Image}},'
    '"start":{{json .State.StartedAt}},"restarts":{{json .RestartCount}},'
    '"running":{{json .State.Running}},"paused":{{json .State.Paused}},'
    '"restarting":{{json .State.Restarting}},"mounts":{{json .Mounts}},'
    '"networks":{{json .NetworkSettings.Networks}},"network_mode":{{json .HostConfig.NetworkMode}},'
    '"worker_files":{{if eq .Name "/radioflix-timefree-worker-1"}}'
    '{{json (index .Config.Labels "com.docker.compose.project.config_files")}}{{else}}null{{end}}}'
)


def required_string(value):
    if not isinstance(value, str) or not value:
        raise ValueError("missing Docker metadata")
    return value


def canonical(row):
    restarts = row["restarts"]
    if (row["running"] is not True or row["paused"] is not False or row["restarting"] is not False
            or type(restarts) is not int or restarts < 0):
        raise ValueError("container not stably running")
    if not isinstance(row["mounts"], list) or not isinstance(row["networks"], dict):
        raise ValueError("missing mount or network metadata")
    mounts = {}
    for mount in row["mounts"]:
        kind = required_string(mount["Type"])
        target = required_string(mount["Destination"])
        if not target.startswith("/") or target in mounts or type(mount["RW"]) is not bool:
            raise ValueError("invalid mount metadata")
        # tmpfs has no stable source path. For bind and volume require one.
        source = mount.get("Source", "")
        if not isinstance(source, str) or (kind in ("bind", "volume") and not source):
            raise ValueError("invalid mount source")
        mounts[target] = (kind, source, mount["RW"], mount.get("Name"), mount.get("Propagation"))
    networks = {name: (required_string(net["NetworkID"]), required_string(net["EndpointID"]))
                for name, net in row["networks"].items()}
    core = {k: required_string(row[k]) for k in ("id", "image", "start", "network_mode")}
    return dict(core, restarts=restarts, mounts=mounts, networks=networks)


def historical_paths_present(worker):
    label = worker.get("worker_files")
    paths = [Path(p.strip()) for p in label.split(",")] if isinstance(label, str) and label else []
    return bool(paths) and all(p.is_absolute() and p.is_file() for p in paths)


def evaluate(output, names):
    rows = [json.loads(line) for line in output.splitlines()]
    if sorted(r["name"] for r in rows) != sorted("/"+name for name in names):
        raise ValueError("container list differs")
    state = {row["name"]: canonical(row) for row in rows}
    worker = next(row for row in rows if row["name"] == "/"+names[0])
    history = historical_paths_present(worker)
    # The historical label is deliberately separate; the witness cannot repair it.
    payload = json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(b"radioflix-protected-witness-v1\n" + payload).hexdigest(), history


def snapshot():
    result = subprocess.run(["docker", "container", "inspect", "--format", FORMAT, *NAMES],
                            capture_output=True, text=True, check=True, timeout=20)
    return evaluate(result.stdout, NAMES)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only witness for the protected RadioFlix services")
    parser.add_argument("--expect", type=str, metavar="SHA256")
    args = parser.parse_args(argv)
    if args.expect is not None and re.fullmatch(r"[0-9a-f]{64}", args.expect) is None:
        print("protected_services.snapshot: NEEDS ACTION")
        return 2
    try:
        digest, history = snapshot()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print("protected_services.snapshot: NEEDS ACTION")
        return 2
    print("protected_services.snapshot: PASS")
    print(f"protected_services.fingerprint: {digest}")
    print(f"historical_worker_compose_files_present: {'PASS' if history else 'NEEDS ACTION'}")
    comparison = "NOT COMPARED" if args.expect is None else "PASS" if digest == args.expect else "NEEDS ACTION"
    print(f"protected_services.unchanged: {comparison}")
    print("restricted_audit_performed: false")
    print("deployment_authorized: false")
    return 2 if comparison == "NEEDS ACTION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
