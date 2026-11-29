#!/usr/bin/env python3
"""Restricted SSH forced-command: emit only allowlisted NAS safety checks.

Install this file root-owned. Do not grant an SSH key unrestricted Docker access.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


CONTAINERS = {
    "cloudflared": "cloudflared",
    "frontend": "radioflix-frontend",
    "backend": "radioflix-backend",
    "gateway": "radioflix-rfriends-gateway-1",
    "worker": "radioflix-timefree-worker-1",
}


def inspect(kind: str, name: str) -> dict | None:
    """Inspect a fixed target without leaking Docker's potentially sensitive stderr."""
    try:
        process = subprocess.run(
            ["docker", kind, "inspect", name],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": "/nonexistent"},
        )
        if process.returncode:
            return None
        items = json.loads(process.stdout)
        return items[0] if isinstance(items, list) and len(items) == 1 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None


def flag_is(container: dict | None, key: str, expected: str) -> bool:
    if not container:
        return False
    entries = container.get("Config", {}).get("Env") or []
    values = [part.partition("=")[2] for part in entries if isinstance(part, str) and part.partition("=")[0] == key]
    return values == [expected]


def compose_files_exist(container: dict | None) -> bool:
    if not container:
        return False
    label = (container.get("Config", {}).get("Labels") or {}).get("com.docker.compose.project.config_files")
    paths = [part.strip() for part in label.split(",")] if isinstance(label, str) else []
    return bool(paths) and all(Path(path).is_file() for path in paths if path) and all(paths)


def no_published_ports(container: dict | None) -> bool:
    if not container:
        return False
    host = container.get("HostConfig") or {}
    mode = host.get("NetworkMode")
    # Host networking and another container's network namespace can expose
    # listeners without any PortBindings. Treat unknown modes as unsafe.
    if not isinstance(mode, str) or not mode or mode == "host" or mode.startswith(("container:", "service:")):
        return False
    bindings = host.get("PortBindings") or {}
    runtime_bindings = (container.get("NetworkSettings") or {}).get("Ports") or {}
    return all(not value for value in bindings.values()) and all(not value for value in runtime_bindings.values())


def is_running(container: dict | None) -> bool:
    return bool(container and container.get("State", {}).get("Running") is True)


def is_readonly(container: dict | None) -> bool:
    return bool(container and container.get("HostConfig", {}).get("ReadonlyRootfs") is True)


def inspect_checks() -> dict[str, bool]:
    items = {key: inspect("container", name) for key, name in CONTAINERS.items()}
    tunnel = inspect("network", "radioflix-tunnel")
    members = {
        item.get("Name")
        for item in (tunnel or {}).get("Containers", {}).values()
        if isinstance(item, dict)
    }
    return {
        "all_containers_running": all(is_running(item) for item in items.values()),
        "tunnel_is_internal_bridge": bool(tunnel and tunnel.get("Internal") is True and tunnel.get("Driver") == "bridge"),
        "tunnel_has_only_expected_members": members == {"cloudflared", "radioflix-frontend"} if tunnel else False,
        "frontend_host_ports_closed": no_published_ports(items["frontend"]),
        "backend_host_ports_closed": no_published_ports(items["backend"]),
        "backend_rfriends_writes_disabled": flag_is(items["backend"], "RFRIENDS_ENABLE_WRITES", "0"),
        "gateway_rfriends_writes_disabled": flag_is(items["gateway"], "RFRIENDS_ENABLE_WRITES", "0"),
        "backend_timefree_writes_disabled": flag_is(items["backend"], "RADIOFLIX_TIMEFREE_ENABLE_WRITES", "0"),
        "worker_timefree_writes_disabled": flag_is(items["worker"], "RADIOFLIX_TIMEFREE_ENABLE_WRITES", "0"),
        "worker_boot_disabled": flag_is(items["worker"], "RADIOFLIX_TIMEFREE_BOOT_MODE", "disabled"),
        "gateway_rootfs_readonly": is_readonly(items["gateway"]),
        "worker_rootfs_readonly": is_readonly(items["worker"]),
        "backend_compose_files_present": compose_files_exist(items["backend"]),
        "worker_compose_files_present": compose_files_exist(items["worker"]),
    }


def main() -> int:
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "radioflix-audit-v1":
        print("Audit command refused", file=sys.stderr)
        return 2
    try:
        checks = inspect_checks()
    except Exception:
        # Neither Docker errors nor container metadata may reach a public CI log.
        print("NAS inspection failed", file=sys.stderr)
        return 1
    print(json.dumps({"schema": "radioflix-nas-readonly-v1", "checks": checks}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
