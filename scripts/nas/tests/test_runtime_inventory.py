"""Ensure runtime snapshots remain bounded, read-only and secret-free."""

from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "runtime_inventory.py"
spec = importlib.util.spec_from_file_location("runtime_inventory", SCRIPT)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


def fixture(*, running=True):
    return {
        "Image": "sha256:" + "a" * 64,
        "State": {"Running": running},
        "Config": {
            "User": "10001:20000",
            "Env": ["RFRIENDS_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=0",
                    "RADIOFLIX_TIMEFREE_BOOT_MODE=disabled",
                    "AWS_SECRET_ACCESS_KEY=very-secret-value", "RFRIENDS_TOKEN=private-token"],
            "Labels": {
                "com.docker.compose.project.config_files": "/tmp/radioflix-prod-dryrun.EXAMPLE/backend-only-override.json",
                "com.docker.compose.private": "super-secret-label",
            },
        },
        "HostConfig": {"ReadonlyRootfs": True, "Privileged": False, "NetworkMode": "radioflix_default"},
        "NetworkSettings": {
            "Networks": {"radioflix_default": {}, "secrets-private-network": {}},
            "Ports": {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8001"}]},
        },
        "Mounts": [
            {"Destination": "/data", "Source": "/secret/location/private", "RW": False, "Type": "volume"},
            {"Destination": "/run/secrets/rfriends_token", "Source": "/secret/key/path", "RW": False, "Type": "bind"},
        ],
    }


class RuntimeInventoryTests(unittest.TestCase):
    def test_report_does_not_contain_secrets_or_private_paths(self):
        with mock.patch.object(Path, "is_file", return_value=False):
            report = inventory.sanitize(fixture())
        encoded = json.dumps(report)
        for secret in ("very-secret-value", "private-token", "super-secret-label",
                       "/secret/location", "/secret/key", "secrets-private-network", "/tmp/radioflix-prod"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, encoded)
        self.assertEqual(report["image_id"], "sha256:" + "a" * 64)
        self.assertEqual(report["published_ports"], [{"port": 8001, "scope": "all"}])
        self.assertEqual(report["mounts"], [{"target": "/data", "read_only": True, "type": "volume"}])
        self.assertEqual(report["other_mount_count"], 1)
        self.assertEqual(report["other_network_count"], 1)
        self.assertEqual(report["compose_refs"], [{"kind": "temporary", "exists": False,
                                                  "known_name": "backend-only-override.json"}])

    def test_duplicate_or_unknown_safety_flag_never_passes_through(self):
        data = fixture()
        data["Config"]["Env"].extend(["RFRIENDS_ENABLE_WRITES=1", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=secret"])
        flags = inventory.safety_flags(data["Config"]["Env"])
        self.assertEqual(flags["RFRIENDS_ENABLE_WRITES"], "unexpected")
        self.assertEqual(flags["RADIOFLIX_TIMEFREE_ENABLE_WRITES"], "unexpected")
        self.assertNotIn("secret", json.dumps(flags))

    def test_malicious_user_or_image_metadata_are_redacted(self):
        data = fixture()
        data["Image"] = "private-registry-secret"
        data["Config"]["User"] = "private-user;token=secret"
        data["Config"]["Labels"]["com.docker.compose.project.config_files"] = "/secret/path/secret-token.txt"
        with mock.patch.object(Path, "is_file", return_value=False):
            sanitized = inventory.sanitize(data)
        encoded = json.dumps(sanitized)
        self.assertEqual(sanitized["image_id"], "unknown")
        self.assertEqual(sanitized["user"], "redacted")
        self.assertNotIn("secret-token", encoded)

    def test_only_docker_container_inspect_is_called(self):
        commands = []
        def fake_run(command, **kwargs):
            commands.append(command)
            return CompletedProcess(command, 0, json.dumps([fixture()]), "some-sensitive-stderr")
        with mock.patch.object(inventory.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(Path, "is_file", return_value=False):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(inventory.main(), 0)
        self.assertEqual(commands, [["docker", "container", "inspect", name]
                                    for name in inventory.CONTAINERS.values()])
        self.assertNotIn("very-secret-value", output.getvalue())
        self.assertNotIn("some-sensitive-stderr", output.getvalue())
        report = json.loads(output.getvalue())
        self.assertFalse(report["deployment_performed"])
        self.assertFalse(report["deployment_authorized"])

    def test_missing_container_blocks_success(self):
        with mock.patch.object(inventory, "docker_inspect", return_value=None):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(inventory.main(), 2)
        report = json.loads(output.getvalue())
        self.assertEqual(report["containers"]["backend"], {"present": False})

    def test_invalid_bindings_are_not_echoed(self):
        bindings = {"top-secret-port": [
            {"HostIp": "token-value", "HostPort": "PRIVATE"},
            {"HostIp": "0.0.0.0", "HostPort": "99999"},
            {"HostIp": "0.0.0.0", "HostPort": "0"},
            {"HostIp": "0.0.0.0", "HostPort": "1" * 10000},
        ]}
        self.assertEqual(inventory.safe_port_bindings(bindings), [])


if __name__ == "__main__":
    unittest.main()
