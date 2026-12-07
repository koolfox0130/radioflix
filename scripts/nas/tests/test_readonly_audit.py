import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock


MODULE = Path(__file__).resolve().parents[1] / "radioflix_readonly_audit.py"
spec = importlib.util.spec_from_file_location("radioflix_readonly_audit", MODULE)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def container(*, env=(), ports=None, runtime_ports=None, network_mode="radioflix_default", running=True, readonly=False, compose_files="/exists/compose.yml"):
    return {
        "Config": {"Env": list(env), "Labels": {"com.docker.compose.project.config_files": compose_files}},
        "HostConfig": {"PortBindings": ports or {}, "NetworkMode": network_mode, "ReadonlyRootfs": readonly},
        "NetworkSettings": {"Ports": runtime_ports or {}},
        "State": {"Running": running},
    }


class AuditTests(unittest.TestCase):
    def test_requires_exact_forced_command(self):
        with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "docker ps"}):
            with mock.patch.object(audit, "inspect_checks") as checks:
                with mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(audit.main(), 2)
                checks.assert_not_called()

    def test_flags_fail_closed_on_missing_duplicate_and_wrong_value(self):
        self.assertFalse(audit.flag_is(None, "RFRIENDS_ENABLE_WRITES", "0"))
        self.assertFalse(audit.flag_is(container(env=["SECRET=value"]), "RFRIENDS_ENABLE_WRITES", "0"))
        self.assertFalse(audit.flag_is(container(env=["RFRIENDS_ENABLE_WRITES=1"]), "RFRIENDS_ENABLE_WRITES", "0"))
        self.assertFalse(audit.flag_is(container(env=["RFRIENDS_ENABLE_WRITES=0", "RFRIENDS_ENABLE_WRITES=1"]), "RFRIENDS_ENABLE_WRITES", "0"))
        self.assertTrue(audit.flag_is(container(env=["SECRET=private", "RFRIENDS_ENABLE_WRITES=0"]), "RFRIENDS_ENABLE_WRITES", "0"))

    def test_compose_input_check_does_not_print_paths(self):
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda self: str(self) == "/exists/compose.yml"):
            self.assertTrue(audit.compose_files_exist(container()))
            self.assertFalse(audit.compose_files_exist(container(compose_files="/exists/compose.yml,/missing/secret.yml")))

    def test_checks_are_bounded_and_no_raw_secrets_escape(self):
        items = {
            "cloudflared": container(),
            "radioflix-frontend": container(ports={"3000/tcp": [{"HostPort": "3001"}]}),
            "radioflix-backend": container(env=["SECRET=do-not-print", "RFRIENDS_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=0"]),
            "radioflix-rfriends-gateway-1": container(env=["RFRIENDS_ENABLE_WRITES=0"], readonly=True),
            "radioflix-timefree-worker-1": container(env=["RADIOFLIX_TIMEFREE_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_BOOT_MODE=disabled"], readonly=True),
            "radioflix-tunnel": {"Internal": True, "Driver": "bridge", "Containers": {"a": {"Name": "cloudflared"}, "b": {"Name": "radioflix-frontend"}}},
        }
        with mock.patch.object(audit, "inspect", side_effect=lambda kind, name: items.get(name)):
            with mock.patch.object(Path, "is_file", return_value=True):
                with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "radioflix-audit-v1"}):
                    with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                        self.assertEqual(audit.main(), 0)
                        payload = out.getvalue()
        self.assertNotIn("do-not-print", payload)
        self.assertNotIn("/exists/", payload)
        checks = json.loads(payload)["checks"]
        self.assertTrue(checks["all_containers_running"])
        self.assertTrue(checks["tunnel_has_only_expected_members"])
        self.assertFalse(checks["frontend_host_ports_closed"])
        self.assertTrue(checks["backend_rfriends_writes_disabled"])

    def test_missing_worker_history_and_unclosed_backend_are_distinct_failures(self):
        items = {
            "cloudflared": container(),
            "radioflix-frontend": container(),
            "radioflix-backend": container(env=["RFRIENDS_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES=0"]),
            "radioflix-rfriends-gateway-1": container(env=["RFRIENDS_ENABLE_WRITES=0"], readonly=True),
            "radioflix-timefree-worker-1": container(
                env=["RADIOFLIX_TIMEFREE_ENABLE_WRITES=0", "RADIOFLIX_TIMEFREE_BOOT_MODE=disabled"],
                readonly=True, compose_files="/exists/compose.yml,/missing/worker-image-pin.yml",
            ),
            "radioflix-tunnel": {"Internal": True, "Driver": "bridge", "Containers": {
                "a": {"Name": "cloudflared"}, "b": {"Name": "radioflix-frontend"},
            }},
        }
        backend = items["radioflix-backend"]
        for backend_closed in (False, True):
            with self.subTest(backend_closed=backend_closed):
                backend["NetworkSettings"]["Ports"] = (
                    {} if backend_closed else {"8000/tcp": [{"HostPort": "8001"}]}
                )
                with mock.patch.object(audit, "inspect", side_effect=lambda kind, name: items.get(name)):
                    with mock.patch.object(Path, "is_file", autospec=True,
                                           side_effect=lambda path: str(path) == "/exists/compose.yml"):
                        with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "radioflix-audit-v1"}):
                            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                                # A valid report can be transferred even when checks fail.
                                self.assertEqual(audit.main(), 0)
                                payload = out.getvalue()
                self.assertNotIn("/missing/", payload)
                report = json.loads(payload)
                self.assertEqual(report["schema"], "radioflix-nas-readonly-v1")
                self.assertEqual(len(report["checks"]), 14)
                failed = {"worker_compose_files_present"}
                if not backend_closed:
                    failed.add("backend_host_ports_closed")
                self.assertEqual({key for key, ok in report["checks"].items() if not ok}, failed)

    def test_missing_items_fail_closed(self):
        with mock.patch.object(audit, "inspect", return_value=None):
            checks = audit.inspect_checks()
        self.assertEqual(set(checks.values()), {False})

    def test_host_network_cannot_pass_as_closed_without_port_bindings(self):
        self.assertFalse(audit.no_published_ports(container(network_mode="host")))
        self.assertFalse(audit.no_published_ports(container(network_mode="container:1234")))
        self.assertFalse(audit.no_published_ports(container(network_mode="service:frontend")))
        self.assertFalse(audit.no_published_ports(container(network_mode="")))
        self.assertTrue(audit.no_published_ports(container(network_mode="radioflix_default")))

    def test_runtime_port_binding_is_checked_too(self):
        self.assertFalse(audit.no_published_ports(container(runtime_ports={"3000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "3001"}]})))
        self.assertTrue(audit.no_published_ports(container(runtime_ports={"3000/tcp": None})))

    def test_docker_inspection_is_bounded_and_does_not_echo_errors(self):
        response = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="SECRET=private")
        with mock.patch.object(subprocess, "run", return_value=response) as run:
            self.assertIsNone(audit.inspect("container", "radioflix-backend"))
        args, options = run.call_args
        self.assertEqual(args[0], ["docker", "container", "inspect", "radioflix-backend"])
        self.assertTrue(options["capture_output"])
        self.assertEqual(options["timeout"], 8)

    def test_unexpected_original_command_does_not_read_docker(self):
        with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "radioflix-audit-v1; id"}):
            with mock.patch.object(audit, "inspect_checks") as checks:
                with mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(audit.main(), 2)
                checks.assert_not_called()


if __name__ == "__main__":
    unittest.main()
