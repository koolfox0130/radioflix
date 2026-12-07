"""Regression tests for the non-mutating, redacted NAS ingress preflight."""

from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


TARGET = Path(__file__).resolve().parents[1] / "ingress_preflight.py"
SPEC = importlib.util.spec_from_file_location("ingress_preflight", TARGET)
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


def live(*, env=(), mounts=(), readonly=False, image="sha256:abc", running=True,
         compose_files="/nas/persistent.yml"):
    return {
        "State": {"Running": running},
        "Image": image,
        "Config": {
            "Env": list(env) + ["PRIVATE_TOKEN=do-not-print"],
            "Labels": {"com.docker.compose.project.config_files": compose_files},
        },
        "HostConfig": {"ReadonlyRootfs": readonly},
        "Mounts": [{"Destination": name, "RW": not ro} for name, ro in mounts],
    }


def model():
    backend_mounts = [("/recordings", True), ("/data", False), ("/native-reservations", True)]
    worker_mounts = [("/data", True), ("/run/timefree", False)]
    items = {
        "frontend": live(),
        "backend": live(env=["RFRIENDS_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=0"], mounts=backend_mounts),
        "gateway": live(env=["RFRIENDS_ENABLE_WRITES=0"], readonly=True),
        "worker": live(env=["RFRIENDS_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=0",
                            "RADIOFLIX_TIMEFREE_BOOT_MODE=disabled"], mounts=worker_mounts, readonly=True),
    }
    def volumes(mounts):
        return [{"target": name, "read_only": ro} for name, ro in mounts]
    config = {
        "services": {
            "frontend": {"image": "sha256:abc", "ports": [], "networks": {"default": {}, "radioflix-tunnel": {}}},
            "backend": {"image": "sha256:abc", "ports": [], "networks": {"default": {}, "rfriends-adapter": {}, "local-ai-lab": {}},
                        "volumes": volumes(backend_mounts)},
            "timefree-worker": {"volumes": volumes(worker_mounts)},
        }
    }
    network = {"Internal": True, "Driver": "bridge", "Containers": {
        "x": {"Name": "cloudflared"}, "y": {"Name": "radioflix-frontend"}}}
    return items, network, config


class IngressPreflightTests(unittest.TestCase):
    def test_valid_readonly_candidate_checks_pass_but_never_authorizes_deploy(self):
        containers, tunnel, candidate = model()
        with mock.patch.object(Path, "is_file", return_value=True):
            with mock.patch.object(preflight, "docker_json", return_value=[{"Id": "sha256:abc"}]):
                checks = preflight.evaluate(containers, tunnel, candidate, root=Path("/nas"))
        self.assertEqual(set(checks.values()), {True})

    def test_missing_temporary_compose_input_blocks_recreate(self):
        containers, tunnel, candidate = model()
        containers["backend"]["Config"]["Labels"]["com.docker.compose.project.config_files"] += ",/tmp/expired.json"
        with mock.patch.object(Path, "is_file", side_effect=lambda self: str(self) != "/tmp/expired.json", autospec=True):
            with mock.patch.object(preflight, "docker_json", return_value=[{"Id": "sha256:abc"}]):
                checks = preflight.evaluate(containers, tunnel, candidate, root=Path("/nas"))
        self.assertFalse(checks["all_runtime_compose_files_exist"])

    def test_mutable_or_wrong_image_blocks_recreate(self):
        containers, tunnel, candidate = model()
        candidate["services"]["frontend"]["image"] = "radioflix-frontend:latest"
        with mock.patch.object(Path, "is_file", return_value=True):
            with mock.patch.object(preflight, "docker_json", return_value=[{"Id": "sha256:WRONG"}]):
                checks = preflight.evaluate(containers, tunnel, candidate, root=Path("/nas"))
        self.assertFalse(checks["candidate_frontend_image_pinned"])
        self.assertFalse(checks["candidate_backend_image_pinned"])

    def test_different_mount_permission_blocks_recreate(self):
        containers, tunnel, candidate = model()
        candidate["services"]["backend"]["volumes"][0]["read_only"] = False
        with mock.patch.object(Path, "is_file", return_value=True):
            with mock.patch.object(preflight, "docker_json", return_value=[{"Id": "sha256:abc"}]):
                checks = preflight.evaluate(containers, tunnel, candidate, root=Path("/nas"))
        self.assertFalse(checks["candidate_backend_mount_modes_match"])

    def test_host_port_or_unexpected_network_blocks_candidate(self):
        containers, tunnel, candidate = model()
        candidate["services"]["backend"]["ports"] = [{"published": "8001", "target": 8000}]
        candidate["services"]["backend"]["networks"]["radioflix-tunnel"] = {}
        with mock.patch.object(Path, "is_file", return_value=True):
            with mock.patch.object(preflight, "docker_json", return_value=[{"Id": "sha256:abc"}]):
                checks = preflight.evaluate(containers, tunnel, candidate, root=Path("/nas"))
        self.assertFalse(checks["candidate_both_host_ports_closed"])
        self.assertFalse(checks["candidate_frontend_tunnel_only"])

    def test_duplicate_safety_flag_is_not_accepted(self):
        item = live(env=["RFRIENDS_ENABLE_WRITES=0", "RFRIENDS_ENABLE_WRITES=1"])
        self.assertFalse(preflight.environment_has(item, "RFRIENDS_ENABLE_WRITES", "0"))

    def test_missing_container_or_network_is_not_accepted(self):
        containers, _, candidate = model()
        containers["worker"] = None
        with mock.patch.object(preflight, "docker_json", return_value=None):
            checks = preflight.evaluate(containers, None, candidate, root=Path("/nas"))
        self.assertFalse(checks["all_containers_running"])
        self.assertFalse(checks["tunnel_is_expected_internal_network"])
        self.assertFalse(checks["candidate_worker_mount_modes_match"])

    def test_empty_ports_does_not_mask_host_network(self):
        self.assertFalse(preflight.candidate_does_not_publish({"ports": [], "network_mode": "host"}))
        self.assertFalse(preflight.candidate_does_not_publish({"ports": [], "network_mode": "container:other"}))
        self.assertFalse(preflight.candidate_does_not_publish({"ports": [], "network_mode": ""}))
        self.assertTrue(preflight.candidate_does_not_publish({"ports": []}))

    def test_main_performs_only_inspect_and_compose_config_without_leaking_secrets(self):
        containers, tunnel, candidate = model()
        seen = []
        def fake_docker(command, **kwargs):
            seen.append(command)
            if command[1] == "compose":
                return candidate
            if command[1:3] == ["container", "inspect"]:
                role = next(role for role, name in preflight.CONTAINERS.items() if name == command[-1])
                return [containers[role]]
            if command[1:3] == ["network", "inspect"]:
                return [tunnel]
            if command[1:3] == ["image", "inspect"]:
                return [{"Id": "sha256:abc"}]
            self.fail("Unexpected Docker command")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in preflight.COMPOSE_FILES:
                (root / name).touch()
            with mock.patch.object(Path, "is_file", return_value=True):
                with mock.patch.object(preflight, "docker_json", side_effect=fake_docker):
                    output = StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(preflight.main(["--root", directory]), 0)
        printed = output.getvalue()
        self.assertIn("deployment_authorized: false", printed)
        self.assertIn("deployment_performed: false", printed)
        self.assertNotIn("do-not-print", printed)
        self.assertNotIn("/nas/persistent.yml", printed)
        self.assertFalse(any("up" in command or "build" in command or "restart" in command for command in seen))

    def test_missing_worker_history_stops_cli_despite_other_candidate_checks(self):
        containers, tunnel, candidate = model()
        seen = []

        def docker(command, **kwargs):
            seen.append(command)
            if command[1] == "compose" and command[-3:] == ["config", "--format", "json"]:
                return candidate
            if command[1:3] == ["container", "inspect"]:
                role = next(role for role, name in preflight.CONTAINERS.items() if name == command[-1])
                return [containers[role]]
            if command[1:3] == ["network", "inspect"]:
                return [tunnel]
            if command[1:3] == ["image", "inspect"]:
                return [{"Id": "sha256:abc"}]
            self.fail("Unexpected Docker command")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in preflight.COMPOSE_FILES:
                (root / name).touch()
            present = root / "persistent.yml"
            present.touch()
            for container in containers.values():
                container["Config"]["Labels"]["com.docker.compose.project.config_files"] = str(present)
            missing = root / "historical-worker-image-pin.yml"
            containers["worker"]["Config"]["Labels"]["com.docker.compose.project.config_files"] += (
                f",{missing}"
            )
            with mock.patch.object(preflight, "docker_json", side_effect=docker):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(preflight.main(["--root", directory]), 2)

        lines = output.getvalue().splitlines()
        self.assertEqual([line for line in lines if line.endswith("NEEDS ACTION")],
                         ["all_runtime_compose_files_exist: NEEDS ACTION"])
        self.assertIn("candidate_both_host_ports_closed: PASS", lines)
        self.assertIn("writes_disabled: PASS", lines)
        self.assertIn("deployment_authorized: false", lines)
        self.assertIn("deployment_performed: false", lines)
        self.assertNotIn(str(missing), output.getvalue())
        self.assertTrue(seen)

    def test_missing_input_does_not_try_docker_or_disclose_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(preflight, "docker_json") as docker:
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(preflight.main(["--root", directory]), 2)
                docker.assert_not_called()
                self.assertNotIn(directory, output.getvalue())


if __name__ == "__main__":
    unittest.main()
