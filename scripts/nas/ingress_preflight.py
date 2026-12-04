#!/usr/bin/env python3
"""Read-only NAS ingress preflight; never authorize or perform deployment.

Uses Docker inspect and Compose config only. The effective Compose JSON can
contain secret environment values, so no raw subprocess output is displayed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys


COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.rfriends.yml",
    "docker-compose.timefree-disabled.yml",
    "docker-compose.private-ingress.yml",
)
CONTAINERS = {
    "frontend": "radioflix-frontend",
    "backend": "radioflix-backend",
    "gateway": "radioflix-rfriends-gateway-1",
    "worker": "radioflix-timefree-worker-1",
}


def docker_json(command: list[str], *, cwd: Path) -> object | None:
    """Never expose Docker errors, stdout or configuration in diagnostics."""
    try:
        result = subprocess.run(
            command, cwd=cwd, text=True, capture_output=True,
            check=False, timeout=25,
        )
        if result.returncode:
            return None
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None


def one_item(value: object) -> dict | None:
    return value[0] if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict) else None


def environment_has(container: dict | None, key: str, value: str) -> bool:
    if not container:
        return False
    env = (container.get("Config") or {}).get("Env") or []
    found = [item.partition("=")[2] for item in env
             if isinstance(item, str) and item.partition("=")[0] == key]
    return found == [value]


def live_mount_signature(container: dict | None) -> dict[str, bool] | None:
    if not container or not isinstance(container.get("Mounts"), list):
        return None
    mounts: dict[str, bool] = {}
    for item in container["Mounts"]:
        if not isinstance(item, dict) or not isinstance(item.get("Destination"), str) or type(item.get("RW")) is not bool:
            return None
        dest = item["Destination"]
        if dest in mounts:
            return None
        mounts[dest] = not item["RW"]
    return mounts


def candidate_mount_signature(service: dict | None) -> dict[str, bool] | None:
    if not isinstance(service, dict) or not isinstance(service.get("volumes"), list):
        return None
    mounts: dict[str, bool] = {}
    for item in service["volumes"]:
        if not isinstance(item, dict) or not isinstance(item.get("target"), str):
            return None
        target = item["target"]
        if target in mounts:
            return None
        mounts[target] = item.get("read_only") is True
    return mounts


def compose_references_exist(container: dict | None) -> bool:
    if not container:
        return False
    label = ((container.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project.config_files")
    if not isinstance(label, str) or not label:
        return False
    parts = [part.strip() for part in label.split(",")]
    return all(part and Path(part).is_file() for part in parts)


def pinned_image_matches(service: dict | None, container: dict | None, root: Path) -> bool:
    if not isinstance(service, dict) or not container:
        return False
    ref = service.get("image")
    if not isinstance(ref, str) or not (ref.startswith("sha256:") or "@sha256:" in ref):
        return False
    image = one_item(docker_json(["docker", "image", "inspect", ref], cwd=root))
    return bool(image and image.get("Id") == container.get("Image"))


def candidate_does_not_publish(service: dict | None) -> bool:
    if not isinstance(service, dict) or service.get("ports", []) != []:
        return False
    mode = service.get("network_mode")
    return mode is None or (isinstance(mode, str) and bool(mode) and mode != "host"
                            and not mode.startswith(("container:", "service:")))


def evaluate(containers: dict[str, dict | None], tunnel: dict | None,
             model: dict | None, *, root: Path) -> dict[str, bool]:
    services = model.get("services", {}) if isinstance(model, dict) else {}
    if not isinstance(services, dict):
        services = {}
    frontend = services.get("frontend")
    backend = services.get("backend")
    worker = services.get("timefree-worker")
    frontend_nets = frontend.get("networks", {}) if isinstance(frontend, dict) else {}
    backend_nets = backend.get("networks", {}) if isinstance(backend, dict) else {}
    members = {item.get("Name") for item in (tunnel or {}).get("Containers", {}).values() if isinstance(item, dict)}
    return {
        "all_containers_running": all(bool(item and (item.get("State") or {}).get("Running") is True)
                                      for item in containers.values()),
        "all_runtime_compose_files_exist": all(compose_references_exist(item) for item in containers.values()),
        "writes_disabled": all(environment_has(containers[name], "RFRIENDS_ENABLE_WRITES", "0")
                               for name in ("backend", "gateway", "worker"))
                           and all(environment_has(containers[name], "RADIOFLIX_TIMEFREE_ENABLE_WRITES", "0")
                                   for name in ("backend", "worker")),
        "worker_boot_disabled": environment_has(containers["worker"], "RADIOFLIX_TIMEFREE_BOOT_MODE", "disabled"),
        "gateway_worker_readonly": all(bool(containers[name] and
                                            (containers[name].get("HostConfig") or {}).get("ReadonlyRootfs") is True)
                                        for name in ("gateway", "worker")),
        "tunnel_is_expected_internal_network": bool(tunnel and tunnel.get("Internal") is True
                                                    and tunnel.get("Driver") == "bridge"
                                                    and members == {"cloudflared", "radioflix-frontend"}),
        "candidate_both_host_ports_closed": all(candidate_does_not_publish(services.get(name))
                                                for name in ("frontend", "backend")),
        "candidate_frontend_tunnel_only": isinstance(frontend_nets, dict)
                                          and set(frontend_nets) == {"default", "radioflix-tunnel"}
                                          and isinstance(backend_nets, dict)
                                          and {"default", "rfriends-adapter", "local-ai-lab"}.issubset(backend_nets)
                                          and "radioflix-tunnel" not in backend_nets,
        # This only checks destination and read-only mode; source identity and
        # other runtime privileges require separate protected review.
        "candidate_backend_mount_modes_match": live_mount_signature(containers["backend"])
                                               == candidate_mount_signature(backend)
                                               and live_mount_signature(containers["backend"]) is not None,
        "candidate_worker_mount_modes_match": live_mount_signature(containers["worker"])
                                              == candidate_mount_signature(worker)
                                              and live_mount_signature(containers["worker"]) is not None,
        "candidate_frontend_image_pinned": pinned_image_matches(frontend, containers["frontend"], root),
        "candidate_backend_image_pinned": pinned_image_matches(backend, containers["backend"], root),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only RadioFlix ingress preflight; no deployment")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--image-overlay", type=Path, help="Optional reviewed image pin overlay; read-only")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    files = [root / name for name in COMPOSE_FILES]
    if args.image_overlay:
        files.append(args.image_overlay.resolve())
    if not all(file.is_file() for file in files):
        print("STOP: required Compose input missing (paths redacted)")
        return 2
    command = ["docker", "compose"]
    for path in files:
        command.extend(("-f", str(path)))
    model = docker_json([*command, "config", "--format", "json"], cwd=root)
    containers = {
        role: one_item(docker_json(["docker", "container", "inspect", name], cwd=root))
        for role, name in CONTAINERS.items()
    }
    tunnel = one_item(docker_json(["docker", "network", "inspect", "radioflix-tunnel"], cwd=root))
    checks = evaluate(containers, tunnel, model if isinstance(model, dict) else None, root=root)
    for name, passed in sorted(checks.items()):
        print(f"{name}: {'PASS' if passed else 'NEEDS ACTION'}")
    print("deployment_performed: false")
    print("deployment_authorized: false")
    return 0 if all(checks.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
