#!/usr/bin/env python3
"""Minimal read-only runtime inventory for a NAS administrator to review.

This intentionally omits environment values, host mount sources, credentials,
Docker labels (except sanitized Compose-file existence), and raw Docker errors.
It never opens Compose secrets, changes containers, or approves deployment.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys


CONTAINERS = {
    "frontend": "radioflix-frontend",
    "backend": "radioflix-backend",
    "gateway": "radioflix-rfriends-gateway-1",
    "worker": "radioflix-timefree-worker-1",
    "rfriends3": "rfriends3",
}
SAFE_MOUNT_TARGETS = {
    "/data", "/recordings", "/native-reservations", "/native-timefree",
    "/run/timefree", "/timefree",
}
SAFE_NETWORKS = {
    "radioflix_default", "radioflix_rfriends-adapter", "radioflix-tunnel",
    "local-ai-lab", "none",
}
SAFETY_FLAGS = {
    "RFRIENDS_ENABLE_WRITES": {"0", "1"},
    "RADIOFLIX_TIMEFREE_ENABLE_WRITES": {"0", "1"},
    "RADIOFLIX_TIMEFREE_BOOT_MODE": {"disabled"},
}


def docker_inspect(name: str) -> dict | None:
    try:
        result = subprocess.run(
            ["docker", "container", "inspect", name],
            text=True, capture_output=True, timeout=12, check=False,
        )
        if result.returncode:
            return None
        items = json.loads(result.stdout)
        return items[0] if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict) else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None


def safe_image_id(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) else "unknown"


def safe_port_bindings(value: object) -> list[dict[str, object]]:
    ports: list[dict[str, object]] = []
    if not isinstance(value, dict):
        return ports
    for bindings in value.values():
        if not isinstance(bindings, list):
            continue
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            port = binding.get("HostPort")
            if not isinstance(port, str) or not re.fullmatch(r"[0-9]{1,5}", port):
                continue
            port_number = int(port)
            if not 1 <= port_number <= 65535:
                continue
            address = binding.get("HostIp")
            bind_scope = "all" if address in ("", "0.0.0.0", "::") else (
                "loopback" if address in ("127.0.0.1", "::1") else "specific")
            ports.append({"port": port_number, "scope": bind_scope})
    return sorted(ports, key=lambda item: (item["port"], item["scope"]))


def safe_mounts(value: object) -> tuple[list[dict[str, object]], int]:
    mounts: list[dict[str, object]] = []
    omitted = 0
    if not isinstance(value, list):
        return mounts, omitted
    for item in value:
        if not isinstance(item, dict) or item.get("Destination") not in SAFE_MOUNT_TARGETS:
            omitted += 1
            continue
        mounts.append({
            "target": item["Destination"],
            "read_only": item.get("RW") is False,
            "type": item.get("Type") if item.get("Type") in ("bind", "volume", "tmpfs") else "other",
        })
    return sorted(mounts, key=lambda item: str(item["target"])), omitted


def safe_compose_refs(container: dict) -> list[dict[str, object]]:
    labels = (container.get("Config") or {}).get("Labels") or {}
    label = labels.get("com.docker.compose.project.config_files") if isinstance(labels, dict) else None
    if not isinstance(label, str):
        return []
    entries = []
    for path in label.split(","):
        path = path.strip()
        if not path:
            continue
        filename = Path(path).name
        # Only a non-sensitive fixed filename classification escapes.
        category = "temporary" if path.startswith(("/tmp/", "/var/tmp/")) else "persistent"
        entries.append({"kind": category, "exists": Path(path).is_file(),
                        "known_name": filename if filename in {
                            "docker-compose.yml", "docker-compose.rfriends.yml",
                            "docker-compose.timefree-disabled.yml", "docker-compose.private-ingress.yml",
                            "docker-compose.release.yml", "radioflix-image-pin.yml",
                            "backend-only-override.json",
                        } else "other"})
    return entries


def safety_flags(value: object) -> dict[str, str]:
    found: dict[str, list[str]] = {key: [] for key in SAFETY_FLAGS}
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, str) or "=" not in item:
                continue
            key, content = item.split("=", 1)
            if key in found:
                found[key].append(content)
    return {key: values[0] if len(values) == 1 and values[0] in SAFETY_FLAGS[key]
            else ("missing" if not values else "unexpected") for key, values in found.items()}


def sanitize(container: dict | None) -> dict[str, object]:
    if not isinstance(container, dict):
        return {"present": False}
    config = container.get("Config") or {}
    host = container.get("HostConfig") or {}
    network = container.get("NetworkSettings") or {}
    mounts, omitted = safe_mounts(container.get("Mounts"))
    current_networks = network.get("Networks") or {}
    known = sorted(name for name in current_networks if name in SAFE_NETWORKS) if isinstance(current_networks, dict) else []
    unknown = sum(name not in SAFE_NETWORKS for name in current_networks) if isinstance(current_networks, dict) else -1
    raw_user = config.get("User")
    user = raw_user if isinstance(raw_user, str) and re.fullmatch(r"[A-Za-z0-9_:-]{0,80}", raw_user) else "redacted"
    return {
        "present": True,
        "running": (container.get("State") or {}).get("Running") is True,
        "image_id": safe_image_id(container.get("Image")),
        "user": user,
        "rootfs_read_only": host.get("ReadonlyRootfs") is True,
        "privileged": host.get("Privileged") is True,
        "network_mode": host.get("NetworkMode") if host.get("NetworkMode") in (
            "none", "host", "radioflix_default", "radioflix_rfriends-adapter") else "other",
        "networks": known,
        "other_network_count": unknown,
        "published_ports": safe_port_bindings(network.get("Ports")),
        "mounts": mounts,
        "other_mount_count": omitted,
        "compose_refs": safe_compose_refs(container),
        "safety_flags": safety_flags(config.get("Env")),
    }


def main() -> int:
    data = {role: sanitize(docker_inspect(name)) for role, name in CONTAINERS.items()}
    report = {
        "schema": "radioflix-runtime-inventory-v1",
        "deployment_performed": False,
        "deployment_authorized": False,
        "containers": data,
    }
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
    return 0 if all(value["present"] and value["running"] for value in data.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
