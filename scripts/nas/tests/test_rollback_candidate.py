"""Fail-closed tests for the read-only NAS rollback candidate."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from test_runtime_parity import fixture, parity


SCRIPT_ROOT = Path(__file__).resolve().parents[3]


def models():
    _, _, _, model = fixture()
    model["services"] = {}
    lives, images = {}, {}
    for index, (role, (_, name)) in enumerate(parity.ROLLBACK_TARGETS.items()):
        live, image, candidate, _ = fixture()
        live["Image"] = "sha256:" + str(index + 1) * 64
        image["Id"] = live["Image"]
        live["Config"]["Labels"] = {"com.docker.compose.project": "radioflix", "com.docker.compose.service": name}
        gates = parity.WRITE_KEYS.get(role, {})
        candidate["environment"] = {"TOKEN": "do-not-echo", **gates}
        live["Config"]["Env"] = image["Config"]["Env"] + [
            f"{key}={value}" for key, value in candidate["environment"].items()]
        if role in ("frontend", "backend"):
            host, inner = (3001, 3000) if role == "frontend" else (8001, 8000)
            candidate["ports"] = [{"target": inner, "published": str(host), "protocol": "tcp"}]
            live["HostConfig"].update(PublishAllPorts=False, PortBindings={
                f"{inner}/tcp": [{"HostIp": "", "HostPort": str(host)}]})
        if role == "frontend":
            candidate["networks"] = {"default": None}
            candidate.pop("volumes")
            candidate.pop("image")
            live["Mounts"] = []
            live["Id"] = "fixture-frontend"
            live["NetworkSettings"]["Networks"] = {"radioflix_default": {}, "radioflix-tunnel": {}}
        model["services"][name] = candidate
        lives[role], images[live["Image"]] = live, image
    gateway = {"State": {"Running": True}, "Config": {"Env": ["RFRIENDS_ENABLE_WRITES=0"],
               "Labels": {"com.docker.compose.project": "radioflix", "com.docker.compose.service": "rfriends-gateway"}}}
    model["services"]["rfriends-gateway"] = {"environment": {"RFRIENDS_ENABLE_WRITES": "0"}}
    tunnel = {"Name": "radioflix-tunnel", "Driver": "bridge", "Internal": True,
              "Containers": {"fixture-frontend": {"Name": "radioflix-frontend"},
                             "fixture-tunnel": {"Name": "cloudflared"}}}
    return model, lives, images, gateway, tunnel


class RollbackTests(unittest.TestCase):
    def test_read_only_cli_redacts_and_keeps_backup_unverified(self):
        model, lives, images, gateway, tunnel = models()
        calls = []

        def fake(command, root, *, input_text=None):
            calls.append(command)
            if command[:2] == ["docker", "compose"]:
                self.assertEqual(command[-3:], ["config", "--format", "json"])
                if input_text is None:
                    return model
                self.assertEqual(command[-5:-3], ["-f", "-"])
                overrides = json.loads(input_text)
                rendered = deepcopy(model)
                for name, update in overrides["services"].items():
                    rendered["services"][name].update(update)
                rendered["networks"].update(overrides["networks"])
                return rendered
            if command[1:3] == ["image", "inspect"]:
                return [images[command[-1]]]
            if command[1:3] == ["network", "inspect"]:
                self.assertEqual(command[-1], "radioflix-tunnel")
                return [tunnel]
            self.assertEqual(command[1:3], ["container", "inspect"])
            if command[-1] == "radioflix-rfriends-gateway-1":
                return [gateway]
            return [next(lives[role] for role, (name, _) in parity.ROLLBACK_TARGETS.items() if name == command[-1])]

        with tempfile.TemporaryDirectory() as work, mock.patch.object(parity, "inspect_json", side_effect=fake):
            for name in parity.COMPOSE_FILES:
                (Path(work) / name).touch()
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(parity.main(["--root", work, "--check-rollback-candidate"]), 0)
            log = output.getvalue()
            self.assertIn("frontend.rollback_runtime_matches: PASS", log)
            self.assertIn("backup_restore_verified: false", log)
            self.assertIn("deployment_authorized: false", log)
            self.assertNotIn("do-not-echo", log)
            self.assertNotIn(work, log)
            self.assertNotIn("sha256:", log)
            model["services"]["rfriends-gateway"]["environment"]["RFRIENDS_ENABLE_WRITES"] = "1"
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(parity.main(["--root", work, "--check-rollback-candidate"]), 2)
            self.assertIn("rollback_candidate.write_gates_remain_off: NEEDS ACTION", output.getvalue())

    def test_scope_rejects_any_unexpected_change_and_bad_image_id(self):
        model, lives, _, _, _ = models()
        malicious = deepcopy(model)
        malicious["services"]["rfriends-gateway"]["unexpected"] = "value"
        with mock.patch.object(parity, "inspect_json", return_value=malicious) as docker:
            self.assertIsNone(parity.rollback_model(model, lives, ["docker", "compose"], Path("/nas")))
            docker.assert_called_once()
        lives["frontend"]["Image"] = "--all"
        with mock.patch.object(parity, "inspect_json") as docker:
            self.assertIsNone(parity.rollback_model(model, lives, ["docker", "compose"], Path("/nas")))
            docker.assert_not_called()

    def test_only_empty_generated_ipam_is_allowed(self):
        model, lives, _, _, _ = models()

        def render(command, root, *, input_text=None):
            overlay = json.loads(input_text)
            rendered = deepcopy(model)
            rendered["networks"].update(overlay["networks"])
            rendered["networks"]["radioflix-tunnel"]["ipam"] = ipam
            for name, update in overlay["services"].items():
                rendered["services"][name].update(update)
            return rendered

        with mock.patch.object(parity, "inspect_json", side_effect=render):
            ipam = {}
            self.assertIsNotNone(parity.rollback_model(model, lives, ["docker", "compose"], Path("/nas")))
            ipam = {"config": [{"subnet": "192.0.2.0/24"}]}
            self.assertIsNone(parity.rollback_model(model, lives, ["docker", "compose"], Path("/nas")))

    def test_port_binding_and_tunnel_checks_reject_drift(self):
        model, lives, _, _, tunnel = models()
        frontend = lives["frontend"]
        service = model["services"]["frontend"]
        self.assertTrue(parity.port_bindings_match(frontend, service))
        frontend["HostConfig"]["PortBindings"]["3000/tcp"][0]["HostIp"] = "127.0.0.1"
        self.assertFalse(parity.port_bindings_match(frontend, service))
        self.assertTrue(parity.tunnel_matches(tunnel, frontend))
        tunnel["Containers"]["unexpected"] = {"Name": "extra"}
        self.assertFalse(parity.tunnel_matches(tunnel, frontend))

    def test_real_compose_retains_default_network_and_existing_port(self):
        if shutil.which("docker") is None:
            self.skipTest("Docker CLI unavailable")
        _, lives, *_ = models()
        root = SCRIPT_ROOT
        command = ["docker", "compose", "-p", "radioflix-rollback-check"]
        for name in parity.COMPOSE_FILES:
            command.extend(("-f", str(root / name)))
        baseline = parity.inspect_json([*command, "config", "--format", "json"], root)
        self.assertIsNotNone(baseline)
        candidate = parity.rollback_model(baseline, lives, command, root)
        self.assertIsNotNone(candidate)
        front = candidate["services"]["frontend"]
        self.assertEqual(set(front["networks"]), {"default", "radioflix-tunnel"})
        self.assertEqual(front["ports"], baseline["services"]["frontend"]["ports"])


if __name__ == "__main__":
    unittest.main()
