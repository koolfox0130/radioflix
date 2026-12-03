#!/usr/bin/env python3
"""Read-only comparison of live backend/worker with persistent Compose inputs.

Only prints fixed check names and booleans.  In particular, Docker environment
values, bind sources, image IDs, paths, and subprocess errors stay on the NAS.
This is diagnostic evidence, never a deployment approval or recreation plan.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess


COMPOSE_FILES = (
    "docker-compose.yml", "docker-compose.rfriends.yml",
    "docker-compose.timefree-disabled.yml",
)
TARGETS = {
    "backend": ("radioflix-backend", "backend"),
    "worker": ("radioflix-timefree-worker-1", "timefree-worker"),
}


def inspect_json(command: list[str], root: Path, *, input_text: str | None = None) -> object | None:
    try:
        result = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                input=input_text, timeout=30, check=False)
        if result.returncode:
            return None
        return json.loads(result.stdout)
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None


def one(value: object) -> dict | None:
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return value[0]
    return None


def unique_env(value: object) -> dict[str, str] | None:
    if not isinstance(value, list):
        return None
    result: dict[str, str] = {}
    for item in value:
        if not isinstance(item, str) or "=" not in item:
            return None
        name, content = item.split("=", 1)
        if not name or name in result:
            return None
        result[name] = content
    return result


def candidate_env(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        return None
    return value


def env_matches(live: dict, image: dict | None, service: dict) -> tuple[bool, bool]:
    actual = unique_env((live.get("Config") or {}).get("Env"))
    inherited = unique_env(((image or {}).get("Config") or {}).get("Env"))
    declared = candidate_env(service.get("environment"))
    if actual is None or inherited is None or declared is None:
        return False, False
    return (all(actual.get(k) == v for k, v in declared.items()),
            actual == (inherited | declared))


def mount_signature_runtime(value: object) -> dict[str, tuple[str, str, bool]] | None:
    if not isinstance(value, list):
        return None
    mounts: dict[str, tuple[str, str, bool]] = {}
    for item in value:
        if not isinstance(item, dict):
            return None
        target, kind, read_write = item.get("Destination"), item.get("Type"), item.get("RW")
        source = item.get("Source") if kind == "bind" else item.get("Name")
        if not isinstance(target, str) or not target or target in mounts or not isinstance(source, str) or type(read_write) is not bool:
            return None
        if kind not in ("bind", "volume"):
            return None
        mounts[target] = (kind, str(Path(source).resolve()) if kind == "bind" else source, not read_write)
    return mounts


def mount_signature_compose(service: dict, volume_models: object) -> dict[str, tuple[str, str, bool]] | None:
    volumes = service.get("volumes")
    if not isinstance(volumes, list) or not isinstance(volume_models, dict):
        return None
    mounts: dict[str, tuple[str, str, bool]] = {}
    for item in volumes:
        if not isinstance(item, dict):
            return None
        target, kind, source = item.get("target"), item.get("type"), item.get("source")
        if not isinstance(target, str) or not target or target in mounts or not isinstance(source, str):
            return None
        if kind == "bind":
            source = str(Path(source).resolve())
        elif kind == "volume":
            model = volume_models.get(source)
            if not isinstance(model, dict) or not isinstance(model.get("name"), str):
                return None
            source = model["name"]
        else:
            return None
        mounts[target] = (kind, source, item.get("read_only") is True)
    return mounts


def safety_matches(live: dict, service: dict, image: dict | None) -> bool:
    config, host = live.get("Config") or {}, live.get("HostConfig") or {}
    image_config = (image or {}).get("Config") or {}
    user = service.get("user", image_config.get("User", ""))
    if config.get("User", "") != user:
        return False
    if host.get("ReadonlyRootfs") is not (service.get("read_only") is True):
        return False
    if (host.get("RestartPolicy") or {}).get("Name") != service.get("restart", "no"):
        return False
    if sorted(str(v) for v in host.get("GroupAdd") or []) != sorted(str(v) for v in service.get("group_add") or []):
        return False
    if sorted(host.get("CapDrop") or []) != sorted(service.get("cap_drop") or []):
        return False
    if sorted(host.get("SecurityOpt") or []) != sorted(service.get("security_opt") or []):
        return False
    if host.get("Privileged") is not False:
        return False
    return True


def network_matches(live: dict, service: dict, model: dict) -> bool:
    host = live.get("HostConfig") or {}
    names = (live.get("NetworkSettings") or {}).get("Networks")
    if not isinstance(names, dict):
        return False
    if service.get("network_mode") == "none":
        return host.get("NetworkMode") == "none" and set(names) in (set(), {"none"})
    if service.get("network_mode") is not None:
        return False
    project = model.get("name")
    networks = model.get("networks")
    declared = service.get("networks")
    if not isinstance(project, str) or not isinstance(networks, dict) or not isinstance(declared, dict):
        return False
    expected = set()
    for key in declared:
        net = networks.get(key)
        if not isinstance(net, dict):
            return False
        expected.add(net.get("name", f"{project}_{key}"))
    return set(names) == expected


def image_matches(live: dict, service: dict, root: Path) -> bool:
    image = service.get("image")
    live_id = live.get("Image")
    if not isinstance(image, str) or not image or not isinstance(live_id, str) or not live_id:
        return False
    inspected = one(inspect_json(["docker", "image", "inspect", image], root))
    return bool(inspected and inspected.get("Id") == live_id)


def argv(value: object) -> tuple[str, ...] | None:
    """Normalize an explicitly empty Docker argv; reject unknown shapes."""
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return None


def launch_args(inspected: dict | None, *, image_defaults: bool = False) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    config = (inspected or {}).get("Config")
    if not isinstance(config, dict):
        return None
    # Engine API v1.52+ omits unset defaults from *image* Config. The live
    # container still must supply both fields so an incomplete inspect fails closed.
    if not image_defaults and not {"Cmd", "Entrypoint"} <= config.keys():
        return None
    command, entrypoint = argv(config.get("Cmd")), argv(config.get("Entrypoint"))
    if command is None or entrypoint is None:
        return None
    return command, entrypoint


def launch_matches(live: dict, image: dict | None, service: dict) -> tuple[bool, bool]:
    """Compare persistent Compose with runtime, assuming the live image is pinned."""
    actual, defaults = launch_args(live), launch_args(image, image_defaults=True)
    if actual is None or defaults is None:
        return False, False
    command, entrypoint = service.get("command"), service.get("entrypoint")
    expected_command = (defaults[0] if entrypoint is None else ()) if command is None else argv(command)
    expected_entrypoint = defaults[1] if entrypoint is None else argv(entrypoint)
    if expected_command is None or expected_entrypoint is None or not (expected_command or expected_entrypoint):
        return False, False
    return actual[0] == expected_command, actual[1] == expected_entrypoint


def evaluate(live: dict | None, image: dict | None, service: dict | None,
             model: dict | None, root: Path) -> dict[str, bool]:
    if not isinstance(live, dict) or not isinstance(service, dict) or not isinstance(model, dict):
        return {key: False for key in (
            "running", "image_tag_matches", "declared_environment_matches",
            "no_extra_environment", "mount_sources_and_modes_match",
            "security_settings_match", "network_matches", "command_matches", "entrypoint_matches")}
    declared_env, exact_env = env_matches(live, image, service)
    candidate_mounts = mount_signature_compose(service, model.get("volumes"))
    actual_mounts = mount_signature_runtime(live.get("Mounts"))
    command_matches, entrypoint_matches = launch_matches(live, image, service)
    return {
        "running": (live.get("State") or {}).get("Running") is True,
        "image_tag_matches": image_matches(live, service, root),
        "declared_environment_matches": declared_env,
        "no_extra_environment": exact_env,
        "mount_sources_and_modes_match": actual_mounts is not None and candidate_mounts is not None and actual_mounts == candidate_mounts,
        "security_settings_match": safety_matches(live, service, image),
        "network_matches": network_matches(live, service, model),
        "command_matches": command_matches,
        "entrypoint_matches": entrypoint_matches,
    }


def image_pin_checks(model: object, lives: dict, compose_command: list[str], root: Path,
                     other_checks_pass: bool) -> dict[str, bool]:
    """Prove the in-memory pin changes only image selection; never apply it."""
    checks = {"pin_candidate_other_runtime_checks_match": other_checks_pass,
              "pin_candidate_scope_matches": False,
              **{f"{role}.pin_candidate_image_matches": False for role in TARGETS}}
    services = model.get("services") if isinstance(model, dict) else None
    if not other_checks_pass or not isinstance(services, dict):
        return checks

    overrides = {}
    for role, (_, service_name) in TARGETS.items():
        live = lives.get(role)
        image_id = live.get("Image") if isinstance(live, dict) else None
        if (not isinstance(services.get(service_name), dict) or not isinstance(image_id, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None):
            return checks
        overrides[service_name] = {"image": image_id, "pull_policy": "never"}

    candidate = inspect_json([*compose_command, "-f", "-", "config", "--format", "json"], root,
                             input_text=json.dumps({"services": overrides}))
    expected_services = {**services, **{name: {**services[name], **changes}
                                       for name, changes in overrides.items()}}
    if candidate != {**model, "services": expected_services}:
        return checks

    checks["pin_candidate_scope_matches"] = True
    for role, (_, service_name) in TARGETS.items():
        checks[f"{role}.pin_candidate_image_matches"] = image_matches(lives[role], overrides[service_name], root)
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only RadioFlix runtime parity diagnostic")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check-live-image-pins", action="store_true",
                        help="check a transient local-image candidate without saving or applying it")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    compose_files = [root / name for name in COMPOSE_FILES]
    if not all(path.is_file() for path in compose_files):
        print("STOP: persistent Compose input missing")
        return 2
    command = ["docker", "compose"]
    for path in compose_files:
        command.extend(("-f", str(path)))
    model = inspect_json([*command, "config", "--format", "json"], root)
    success = True
    other_checks_pass = True
    lives = {}
    for role, (name, service_name) in TARGETS.items():
        live = one(inspect_json(["docker", "container", "inspect", name], root))
        lives[role] = live
        image_id = live.get("Image") if live else None
        image = (one(inspect_json(["docker", "image", "inspect", image_id], root))
                 if isinstance(image_id, str) and image_id else None)
        services = model.get("services") if isinstance(model, dict) else None
        service = services.get(service_name) if isinstance(services, dict) else None
        checks = evaluate(live, image, service, model if isinstance(model, dict) else None, root)
        for check, passed in sorted(checks.items()):
            print(f"{role}.{check}: {'PASS' if passed else 'NEEDS ACTION'}")
            success &= passed
            if check != "image_tag_matches":
                other_checks_pass &= passed
        actual_launch = launch_args(live)
        image_launch = launch_args(image, image_defaults=True)
        for index, component in enumerate(("command", "entrypoint")):
            if actual_launch is None or image_launch is None:
                status = "UNKNOWN"
            else:
                status = "SAME" if actual_launch[index] == image_launch[index] else "DIFFERENT"
            print(f"{role}.{component}_vs_running_image: {status}")
    if args.check_live_image_pins:
        pinned = image_pin_checks(model, lives, command, root, other_checks_pass)
        for check, passed in sorted(pinned.items()):
            print(f"{check}: {'PASS' if passed else 'NEEDS ACTION'}")
            success &= passed
    print("read_only: true")
    print("deployment_performed: false")
    print("deployment_authorized: false")
    return 0 if success else 2


if __name__ == "__main__":
    raise SystemExit(main())
