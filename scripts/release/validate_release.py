#!/usr/bin/env python3
"""Validate an immutable RadioFlix release plan; never touch NAS services."""

import argparse
import json
import os
from pathlib import Path
import re
import sys


SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
OWNER = "koolfox0130"


class ReleaseValidationError(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ReleaseValidationError(reason)


def validate_manifest(raw: object, commit: str) -> dict[str, str]:
    _require(bool(SHA_RE.fullmatch(commit)), "commit must be a lowercase 40-hex SHA")
    _require(isinstance(raw, dict), "manifest must be a JSON object")
    _require(set(raw) == {"commit", "backend", "frontend"}, "unexpected manifest fields")
    _require(raw["commit"] == commit, "manifest commit does not match approved CI run")

    for service in ("backend", "frontend"):
        prefix = f"ghcr.io/{OWNER}/radioflix-{service}@"
        ref = raw[service]
        _require(isinstance(ref, str) and ref.startswith(prefix), f"invalid {service} registry/repository")
        _require(bool(DIGEST_RE.fullmatch(ref[len(prefix):])), f"{service} must use an immutable digest")
    return raw


def _environment(service: dict) -> dict[str, str]:
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict(item.split("=", 1) for item in env)
    _require(isinstance(env, dict), "invalid Compose environment")
    return env


def _readonly_mount(service: dict, target: str) -> bool:
    return any(
        isinstance(mount, dict)
        and mount.get("target") == target
        and mount.get("read_only") is True
        for mount in service.get("volumes", [])
    )


def validate_compose(raw: object, manifest: dict[str, str]) -> list[str]:
    _require(isinstance(raw, dict), "Compose output must be JSON")
    services = raw.get("services")
    _require(isinstance(services, dict), "Compose services missing")
    expected = {"backend", "frontend", "rfriends-gateway", "timefree-worker"}
    _require(set(services) == expected, "unexpected/missing Compose services; abort")

    for name in ("backend", "frontend"):
        _require(services[name].get("image") == manifest[name], f"{name} image does not match digest")

    for name in ("backend", "rfriends-gateway", "timefree-worker"):
        _require(_environment(services[name]).get("RFRIENDS_ENABLE_WRITES") == "0", f"{name} rfriends writes enabled")
    for name in ("backend", "timefree-worker"):
        _require(_environment(services[name]).get("RADIOFLIX_TIMEFREE_ENABLE_WRITES") == "0", f"{name} Timefree writes enabled")
    _require(_environment(services["timefree-worker"]).get("RADIOFLIX_TIMEFREE_BOOT_MODE") == "disabled", "Timefree boot mode must be disabled")

    for target in ("/recordings", "/native-reservations", "/run/timefree", "/timefree"):
        _require(_readonly_mount(services["backend"], target), f"backend {target} must be read-only")
    for target in ("/data", "/recordings", "/native-reservations", "/timefree"):
        _require(_readonly_mount(services["timefree-worker"], target), f"Timefree worker {target} must be read-only")
    _require(services["timefree-worker"].get("network_mode") == "none", "Timefree worker must have no network")
    _require(services["rfriends-gateway"].get("read_only") is True, "Gateway root filesystem must be read-only")
    _require(not services["rfriends-gateway"].get("ports"), "Gateway cannot publish ports")

    warnings = []
    for name in ("backend", "frontend"):
        if services[name].get("ports"):
            warnings.append(f"{name} publishes a host port; verify all Cloudflare Access bypass paths on NAS")
    return warnings


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    manifest_parser = commands.add_parser("manifest")
    manifest_parser.add_argument("--file", type=Path, required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.add_argument("--env-file", type=Path, required=True)
    manifest_parser.add_argument("--plan", type=Path, required=True)
    compose_parser = commands.add_parser("compose")
    compose_parser.add_argument("--file", type=Path, required=True)
    compose_parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()

    try:
        if args.command == "manifest":
            manifest = validate_manifest(json.loads(args.file.read_text(encoding="utf-8")), args.commit)
            args.env_file.write_text(
                f"RADIOFLIX_BACKEND_IMAGE={manifest['backend']}\n"
                f"RADIOFLIX_FRONTEND_IMAGE={manifest['frontend']}\n",
                encoding="utf-8",
            )
            os.chmod(args.env_file, 0o600)
            _write_json(args.plan, {
                "commit": manifest["commit"],
                "backend": manifest["backend"],
                "frontend": manifest["frontend"],
                "intended_service_update": ["backend", "frontend"],
                "deployment_performed": False,
                "ready_for_deployment": False,
                "blockers": ["NAS Compose/volumes and SQLite/ownership backup not verified",
                             "Cloudflare Access origin bypass not verified",
                             "GitHub Environment approval and NAS connection not configured"],
            })
            print("Immutable release manifest: validated")
        else:
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
            manifest = validate_manifest({key: plan[key] for key in ("commit", "backend", "frontend")}, plan["commit"])
            warnings = validate_compose(json.loads(args.file.read_text(encoding="utf-8")), manifest)
            plan["compose_validation"] = "passed"
            plan["warnings"] = warnings
            _write_json(args.plan, plan)
            print("Compose safety preflight: validated (no deployment)")
            for warning in warnings:
                print("WARNING:", warning)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
