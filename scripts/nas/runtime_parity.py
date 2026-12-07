#!/usr/bin/env python3
"""Read-only comparison of live RadioFlix services with persistent Compose inputs.

Only prints fixed check names and booleans.  In particular, Docker environment
values, bind sources, image IDs, paths, and subprocess errors stay on the NAS.
This is diagnostic evidence, never a deployment approval or recreation plan.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


COMPOSE_FILES = (
    "docker-compose.yml", "docker-compose.rfriends.yml",
    "docker-compose.timefree-disabled.yml",
)
TARGETS = {
    "backend": ("radioflix-backend", "backend"),
    "worker": ("radioflix-timefree-worker-1", "timefree-worker"),
}


def inspect_json(command: list[str], root: Path, *, input_text: str | None = None,
                 env: dict[str, str] | None = None) -> object | None:
    try:
        result = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                input=input_text, env=env, timeout=30, check=False)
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


TUNNEL = "radioflix-tunnel"
ROLLBACK_TARGETS = {**TARGETS, "frontend": ("radioflix-frontend", "frontend")}
WRITE_KEYS = {
    "backend": {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0"},
    "worker": {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0",
               "RADIOFLIX_TIMEFREE_BOOT_MODE": "disabled"},
    "gateway": {"RFRIENDS_ENABLE_WRITES": "0"},
}


def rollback_plan(model: object, lives: dict) -> tuple[dict, tuple[dict, dict]] | None:
    """Generate only local image pins and the existing frontend tunnel."""
    if not isinstance(model, dict):
        return None
    services, networks = model.get("services"), model.get("networks")
    if not isinstance(services, dict) or not isinstance(networks, dict):
        return None
    front = services.get("frontend")
    if not isinstance(front, dict) or front.get("networks") not in (
            {"default": None}, {"default": {}}):
        return None
    tunnel = {"external": True, "name": TUNNEL}
    # Compose may materialize an empty IPAM object for an external network.
    tunnel_with_empty_ipam = {**tunnel, "ipam": {}}
    if TUNNEL in networks and networks[TUNNEL] not in (tunnel, tunnel_with_empty_ipam):
        return None

    updates = {}
    for role, (_, name) in ROLLBACK_TARGETS.items():
        live = lives.get(role)
        image_id = live.get("Image") if isinstance(live, dict) else None
        if (not isinstance(image_id, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
                or not isinstance(services.get(name), dict)):
            return None
        updates[name] = {"image": image_id, "pull_policy": "never"}
    updates["frontend"]["networks"] = {**front["networks"], TUNNEL: {}}
    expected_services = {**services, **{name: {**services[name], **update}
                                       for name, update in updates.items()}}
    expected = {**model, "services": expected_services, "networks": {**networks, TUNNEL: tunnel}}
    expected_with_empty_ipam = {**expected, "networks": {**expected["networks"], TUNNEL: tunnel_with_empty_ipam}}
    return {"services": updates, "networks": {TUNNEL: tunnel}}, (expected, expected_with_empty_ipam)


def rollback_model(model: object, lives: dict, command: list[str], root: Path) -> dict | None:
    """Return only a strictly scoped in-memory model, never a file."""
    plan = rollback_plan(model, lives)
    if plan is None:
        return None
    overlay, expected = plan
    rendered = inspect_json([*command, "-f", "-", "config", "--format", "json"], root,
                            input_text=json.dumps(overlay))
    return rendered if rendered in expected else None


def save_rollback_overlay(path: Path, overlay: dict, candidate: dict,
                          command: list[str], root: Path) -> bool:
    """Render the staged file before publishing it without overwriting any file."""
    temporary = None
    try:
        parent = path.parent.resolve(strict=True)
        info = parent.stat()
        if (not path.is_absolute() or path.suffix != ".json"
                or parent == Path("/") or parent.is_relative_to(root)
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            return False
        output = parent / path.name
        if output.exists() or output.is_symlink():
            return False
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent,
                                         suffix=".json", prefix=".rollback-stage-", delete=False) as staged:
            temporary = Path(staged.name)
            json.dump(overlay, staged, sort_keys=True)
            staged.write("\n")
            staged.flush()
            os.fsync(staged.fileno())
        rendered = inspect_json([*command, "-f", str(temporary), "config", "--format", "json"], root)
        if rendered != candidate:
            return False
        os.link(temporary, output, follow_symlinks=False)
        temporary.unlink()
        temporary = None
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return True
    except (OSError, ValueError, RuntimeError):
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def verify_saved_rollback_overlay(path: Path, overlay: dict, candidate: dict,
                                  command: list[str], root: Path) -> bool:
    """Check a saved overlay against current inputs without creating any file."""
    expected = (json.dumps(overlay, sort_keys=True) + "\n").encode("utf-8")
    if not path.is_absolute() or path.suffix != ".json":
        return False

    def sample(output: Path):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(output, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != len(expected)):
                return None
            if source.read(len(expected) + 1) != expected:
                return None
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    try:
        parent = path.parent.resolve(strict=True)
        info = parent.stat()
        if (parent == Path("/") or parent.is_relative_to(root)
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            return False
        output = parent / path.name
        before = sample(output)
        if before is None:
            return False
        rendered = inspect_json([*command, "-f", str(output), "config", "--format", "json"], root)
        return rendered == candidate and sample(output) == before
    except (OSError, ValueError, RuntimeError):
        return False


ROLLBACK_ENV = "compose.env"
ROLLBACK_OVERLAY = "rollback.json"
ROLLBACK_ENV_VALUES = {
    "RFRIENDS_AREA": r"JP[0-9]{1,2}",
    "RFRIENDS_ENABLE_WRITES": r"0",
    "RADIOFLIX_BACKEND_IMAGE": r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}(?:@sha256:[0-9a-f]{64})?",
    "RADIOFLIX_GIT_SHA": r"(?:unknown|[0-9a-f]{7,64})",
}


def replay_env_is_scoped(data: bytes) -> bool:
    """Accept only simple, non-secret interpolation inputs; no host dotenv dump."""
    seen = set()
    if not data:
        return True
    for line in data.decode("ascii").removesuffix("\n").split("\n"):
        name, separator, value = line.partition("=")
        if (not separator or name in seen or name not in ROLLBACK_ENV_VALUES
                or re.fullmatch(ROLLBACK_ENV_VALUES[name], value) is None):
            return False
        seen.add(name)
    return True


def bundle_file(path: Path, *, private: bool) -> tuple[tuple, bytes]:
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    limit = 1024 * 1024
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or (private and (info.st_uid != os.geteuid() or info.st_nlink != 1
                                 or stat.S_IMODE(info.st_mode) != 0o600))):
            raise ValueError("unexpected Compose input type or metadata")
        data = source.read(limit + 1)
        if len(data) != info.st_size or identity(os.fstat(source.fileno())) != identity(info):
            raise ValueError("Compose input changed during read")
        return identity(info), data


def verify_saved_rollback_inputs(directory: Path, overlay: dict, candidate: dict,
                                 baseline: dict, command: list[str], root: Path) -> bool:
    """Before cutover, compare saved inputs and full renders without persisting them."""
    project = baseline.get("name")
    if (not directory.is_absolute() or directory == Path("/") or directory.is_relative_to(root)
            or not isinstance(project, str) or re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project) is None):
        return False
    inputs = (*COMPOSE_FILES, ROLLBACK_ENV, ROLLBACK_OVERLAY)

    def snapshot():
        info = directory.lstat()
        if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
                or set(os.listdir(directory)) != set(inputs)):
            raise ValueError("unexpected Compose bundle directory")
        live = {name: bundle_file(root / name, private=False) for name in COMPOSE_FILES}
        saved = {name: bundle_file(directory / name, private=True) for name in inputs}
        return (info.st_dev, info.st_ino), live, saved

    try:
        before = snapshot()
        _, live, saved = before
        if any(live[name][1] != saved[name][1] for name in COMPOSE_FILES):
            return False
        if (saved[ROLLBACK_OVERLAY][1] != (json.dumps(overlay, sort_keys=True) + "\n").encode("utf-8")
                or not replay_env_is_scoped(saved[ROLLBACK_ENV][1])):
            return False
        replay = ["docker", "compose", "--project-directory", str(root), "-p", project,
                  "--env-file", str(directory / ROLLBACK_ENV)]
        for name in (*COMPOSE_FILES, ROLLBACK_OVERLAY):
            replay.extend(("-f", str(directory / name)))
        config = ["config", "--format", "json"]
        # Do not let caller-supplied interpolation or COMPOSE_* overrides
        # silently make a deficient saved bundle pass.
        cli_env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
        return (inspect_json([*replay, *config], root, env=cli_env) == candidate
                and inspect_json([*command, *config], root) == baseline
                and snapshot() == before)
    except (OSError, ValueError, RuntimeError):
        return False


# Exact tracked Compose files reviewed at e01226e. If the NAS differs,
# do not copy unknown YAML or "fix" the working checkout to match.
REVIEWED_ROLLBACK_BASES = {
    "docker-compose.yml": "92dc824bfde70045fd6843206a49385a55feecf7a67dde53825ae1ebe17a3498",
    "docker-compose.rfriends.yml": "aaf7d9d3f1a88f0d1bfd67bed13fdb61c4cc4649a0059221cb9e8b8026ec3299",
    "docker-compose.timefree-disabled.yml": "c5bc6a795a78a5432b52b758a84d09cced4be2542386348623f0722fbb2d5669",
}


def reviewed_rollback_bases(root: Path) -> dict[str, bytes] | None:
    try:
        bases = {name: bundle_file(root / name, private=False)[1] for name in COMPOSE_FILES}
        if {name: hashlib.sha256(data).hexdigest() for name, data in bases.items()} == REVIEWED_ROLLBACK_BASES:
            return bases
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def rollback_environment(candidate: dict) -> bytes | None:
    """Extract only two non-secret values; the overlay already pins the image."""
    try:
        backend = candidate["services"]["backend"]
        values = {"RFRIENDS_AREA": backend["environment"]["RFRIENDS_AREA"],
                  "RADIOFLIX_GIT_SHA": backend["build"]["args"]["RADIOFLIX_GIT_SHA"],
                  "RFRIENDS_ENABLE_WRITES": "0"}
        if all(isinstance(value, str) and re.fullmatch(ROLLBACK_ENV_VALUES[key], value)
               for key, value in values.items()):
            return "".join(f"{key}={value}\n" for key, value in values.items()).encode("ascii")
    except (KeyError, TypeError):
        pass
    return None


def save_rollback_inputs(directory: Path, overlay: dict, candidate: dict, baseline: dict,
                         command: list[str], root: Path) -> bool:
    """Create a fresh private bundle, verify by reading it back, never apply it."""
    if not directory.is_absolute() or directory == Path("/") or directory.is_relative_to(root):
        return False
    bases, env = reviewed_rollback_bases(root), rollback_environment(candidate)
    if bases is None or env is None:
        return False
    files = {**bases, ROLLBACK_ENV: env,
             ROLLBACK_OVERLAY: (json.dumps(overlay, sort_keys=True) + "\n").encode("utf-8")}
    pfd = dfd = None
    written = []
    success = False
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def same_directory():
        current = directory.lstat()
        opened = os.fstat(dfd)
        return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)

    try:
        parent = directory.parent
        if parent == Path("/") or parent.resolve(strict=True) != parent:
            return False
        pfd = os.open(parent, flags)
        info = os.fstat(pfd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return False
        os.mkdir(directory.name, mode=0o700, dir_fd=pfd)  # Exclusive, even for a file or link.
        dfd = os.open(directory.name, flags, dir_fd=pfd)
        for name, data in files.items():
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=dfd)
            written.append(name)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        if (not same_directory() or not verify_saved_rollback_inputs(
                directory, overlay, candidate, baseline, command, root) or not same_directory()):
            return False
        os.fsync(dfd)
        os.fsync(pfd)
        success = True
        return True
    except (OSError, ValueError, RuntimeError):
        return False
    finally:
        if dfd is not None:
            if not success:
                for name in written:
                    try:
                        os.unlink(name, dir_fd=dfd)
                    except OSError:
                        pass
                try:
                    if same_directory():
                        os.rmdir(directory.name, dir_fd=pfd)
                except OSError:
                    pass
            os.close(dfd)
        if pfd is not None:
            os.close(pfd)


def port_bindings_match(live: dict, service: dict) -> bool:
    """Compare requested HostConfig binds, not a network reachability test."""
    host = live.get("HostConfig")
    declared = service.get("ports")
    if not isinstance(host, dict) or "PortBindings" not in host or not isinstance(declared, list) or not declared:
        return False
    actual = host["PortBindings"]
    if not isinstance(actual, dict) or host.get("PublishAllPorts") is not False:
        return False
    expected = {}
    for item in declared:
        if not isinstance(item, dict):
            return False
        target, published = item.get("target"), item.get("published")
        proto = item.get("protocol", "tcp")
        addr = item.get("host_ip", "")
        if (type(target) is not int or not 1 <= target <= 65535
                or not isinstance(published, str) or not published.isascii() or not published.isdigit()
                or len(published) > 5 or not 1 <= int(published) <= 65535
                or proto not in ("tcp", "udp", "sctp") or not isinstance(addr, str)):
            return False
        key = f"{target}/{proto}"
        expected.setdefault(key, []).append({"HostIp": addr, "HostPort": published})
    if set(expected) != set(actual):
        return False
    return all(isinstance(actual[key], list) and len(actual[key]) == len(entries)
               and all(actual[key].count(entry) == entries.count(entry) for entry in entries)
               for key, entries in expected.items())


def project_matches(live: dict | None, project: object, service: str) -> bool:
    config = live.get("Config") if isinstance(live, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    return (isinstance(project, str) and bool(project) and isinstance(labels, dict)
            and labels.get("com.docker.compose.project") == project
            and labels.get("com.docker.compose.service") == service)


def write_gates_match(live: dict | None, expected: dict) -> bool:
    config = live.get("Config") if isinstance(live, dict) else None
    state = live.get("State") if isinstance(live, dict) else None
    env = unique_env(config.get("Env")) if isinstance(config, dict) else None
    return (isinstance(state, dict) and state.get("Running") is True
            and env is not None and all(env.get(k) == v for k, v in expected.items()))


def tunnel_matches(network: dict | None, frontend: dict | None) -> bool:
    if not isinstance(network, dict) or not isinstance(frontend, dict):
        return False
    peers = network.get("Containers")
    if (network.get("Name") != TUNNEL or network.get("Driver") != "bridge"
            or network.get("Internal") is not True or not isinstance(peers, dict) or len(peers) != 2
            or not all(isinstance(peer, dict) for peer in peers.values())):
        return False
    node_id = frontend.get("Id")
    return (isinstance(node_id, str) and node_id in peers
            and peers[node_id].get("Name") == "radioflix-frontend"
            and any(peer.get("Name") == "cloudflared" for peer in peers.values()))


def check_rollback(model: object, command: list[str], root: Path, *, save: Path | None = None,
                   verify: Path | None = None, verify_inputs: Path | None = None,
                   save_inputs: Path | None = None) -> int:
    lives = {role: one(inspect_json(["docker", "container", "inspect", container], root))
             for role, (container, _) in ROLLBACK_TARGETS.items()}
    gateway = one(inspect_json(["docker", "container", "inspect", "radioflix-rfriends-gateway-1"], root))
    tunnel = one(inspect_json(["docker", "network", "inspect", TUNNEL], root))
    candidate = rollback_model(model, lives, command, root)
    project = model.get("name") if isinstance(model, dict) else None
    checks = {
        "rollback_candidate.scope_matches": candidate is not None,
        "rollback_candidate.gateway_project_matches": project_matches(gateway, project, "rfriends-gateway"),
        "rollback_candidate.tunnel_matches": tunnel_matches(tunnel, lives["frontend"]),
        "rollback_candidate.write_gates_remain_off": (
            write_gates_match(gateway, WRITE_KEYS["gateway"])
            and all(write_gates_match(lives[role], WRITE_KEYS[role]) for role in ("backend", "worker"))
            and candidate is not None
            and all(
                (env := candidate_env(candidate["services"].get(service_name, {}).get("environment"))) is not None
                and all(env.get(key) == value for key, value in WRITE_KEYS[role].items())
                for role, service_name in (("backend", "backend"), ("worker", "timefree-worker"),
                                           ("gateway", "rfriends-gateway"))
            )
        ),
    }
    for role, (_, name) in ROLLBACK_TARGETS.items():
        live = lives[role]
        service = candidate["services"][name] if candidate is not None else None
        image = (one(inspect_json(["docker", "image", "inspect", service["image"]], root))
                 if service is not None else None)
        runtime_service = {**service, "volumes": service.get("volumes", [])} if role == "frontend" and service is not None else service
        runtime = evaluate(live, image, runtime_service, candidate, root)
        checks[f"{role}.rollback_runtime_matches"] = all(runtime.values())
        checks[f"{role}.rollback_project_matches"] = project_matches(live, project, name)
        if role in ("frontend", "backend"):
            checks[f"{role}.rollback_ports_match"] = (
                live is not None and service is not None and port_bindings_match(live, service)
            )

    if save is not None:
        plan = rollback_plan(model, lives)
        checks["rollback_overlay.saved_and_compose_verified"] = (
            all(checks.values()) and plan is not None and candidate is not None
            and save_rollback_overlay(save, plan[0], candidate, command, root)
        )
    if verify is not None:
        plan = rollback_plan(model, lives)
        checks["rollback_overlay.saved_matches_current_candidate"] = (
            all(checks.values()) and plan is not None and candidate is not None
            and verify_saved_rollback_overlay(verify, plan[0], candidate, command, root)
        )
    if verify_inputs is not None:
        plan = rollback_plan(model, lives)
        checks["rollback_inputs.saved_match_current_candidate"] = (
            all(checks.values()) and plan is not None and candidate is not None
            and verify_saved_rollback_inputs(verify_inputs, plan[0], candidate, model, command, root)
        )
    if save_inputs is not None:
        plan = rollback_plan(model, lives)
        checks["rollback_inputs.saved_and_compose_verified"] = (
            all(checks.values()) and plan is not None and candidate is not None
            and save_rollback_inputs(save_inputs, plan[0], candidate, model, command, root)
        )
    for name, passed in sorted(checks.items()):
        print(f"{name}: {'PASS' if passed else 'NEEDS ACTION'}")
    print("backup_restore_verified: false")
    print(f"read_only: {'true' if save is None and save_inputs is None else 'false'}")
    print("deployment_performed: false")
    print("deployment_authorized: false")
    return 0 if all(checks.values()) else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RadioFlix runtime parity and rollback-input diagnostics")
    parser.add_argument("--root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-live-image-pins", action="store_true",
                        help="check a transient local-image candidate without saving or applying it")
    mode.add_argument("--check-rollback-candidate", action="store_true",
                      help="compare a transient rollback candidate without saving or applying it")
    mode.add_argument("--save-rollback-overlay", type=Path, metavar="ABSOLUTE_JSON_PATH",
                      help="after all checks pass, save only the rollback overlay; never apply it")
    mode.add_argument("--verify-saved-rollback-overlay", type=Path, metavar="ABSOLUTE_JSON_PATH",
                        help="recheck a previously saved overlay against the current running state")
    mode.add_argument("--verify-saved-rollback-inputs", type=Path, metavar="ABSOLUTE_DIRECTORY",
                      help="compare a previously saved bundle with current pre-cutover inputs")
    mode.add_argument("--check-rollback-reviewed-bases", action="store_true",
                      help="read only: identify whether the current base files are reviewed copies")
    mode.add_argument("--save-rollback-inputs", type=Path, metavar="NEW_ABSOLUTE_DIRECTORY",
                      help="save and verify only reviewed rollback inputs; never apply them")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.check_rollback_reviewed_bases or args.save_rollback_inputs is not None:
        matches = reviewed_rollback_bases(root) is not None
        if args.check_rollback_reviewed_bases or not matches:
            print(f"rollback_inputs.reviewed_bases_match: {'PASS' if matches else 'NEEDS ACTION'}")
            print("read_only: true")
            print("deployment_performed: false")
            print("deployment_authorized: false")
            return 0 if matches else 2
    compose_files = [root / name for name in COMPOSE_FILES]
    if not all(path.is_file() for path in compose_files):
        print("STOP: persistent Compose input missing")
        return 2
    command = ["docker", "compose"]
    for path in compose_files:
        command.extend(("-f", str(path)))
    model = inspect_json([*command, "config", "--format", "json"], root)
    if (args.check_rollback_candidate or args.save_rollback_overlay is not None
            or args.verify_saved_rollback_overlay is not None
            or args.verify_saved_rollback_inputs is not None or args.save_rollback_inputs is not None):
        return check_rollback(model, command, root, save=args.save_rollback_overlay,
                              verify=args.verify_saved_rollback_overlay,
                              verify_inputs=args.verify_saved_rollback_inputs, save_inputs=args.save_rollback_inputs)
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
