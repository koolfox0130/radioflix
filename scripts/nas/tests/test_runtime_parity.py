"""Read-only, redacted comparison with the persistent NAS Compose files."""

from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "runtime_parity.py"
SPEC = importlib.util.spec_from_file_location("runtime_parity", SCRIPT)
parity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parity)
IMAGE_IDS = {"backend": "sha256:" + "a" * 64, "worker": "sha256:" + "b" * 64}


def fixture():
    image = {"Config": {"Env": ["PATH=/bin", "BASE=one"], "User": "", "Cmd": ["run"], "Entrypoint": None}}
    live = {
        "Image": "sha256:live", "State": {"Running": True},
        "Config": {"User": "", "Env": ["PATH=/bin", "BASE=one", "RFRIENDS_ENABLE_WRITES=0", "TOKEN=do-not-echo"], "Cmd": ["run"], "Entrypoint": []},
        "HostConfig": {"ReadonlyRootfs": False, "Privileged": False,
                       "RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": "radioflix_default"},
        "NetworkSettings": {"Networks": {"radioflix_default": {}, "local-ai-lab": {}}},
        "Mounts": [
            {"Type": "bind", "Destination": "/recordings", "Source": "/sensitive/recordings", "RW": False},
            {"Type": "volume", "Destination": "/data", "Name": "radioflix_radioflix-reservations", "RW": True},
        ],
    }
    service = {
        "image": "radioflix-backend", "environment": {"RFRIENDS_ENABLE_WRITES": "0", "TOKEN": "do-not-echo"},
        "restart": "unless-stopped", "networks": {"default": None, "local-ai-lab": None},
        "volumes": [
            {"type": "bind", "target": "/recordings", "source": "/sensitive/recordings", "read_only": True},
            {"type": "volume", "target": "/data", "source": "radioflix-reservations"},
        ],
    }
    model = {
        "name": "radioflix", "services": {"backend": service, "timefree-worker": service},
        "networks": {"default": {"name": "radioflix_default"}, "local-ai-lab": {"name": "local-ai-lab"}},
        "volumes": {"radioflix-reservations": {"name": "radioflix_radioflix-reservations"}},
    }
    return live, image, service, model


class RuntimeParityTests(unittest.TestCase):
    def test_image_pin_candidate_uses_only_readonly_calls_and_keeps_baseline_exit_code(self):
        live, image, _, model = fixture()
        lives = {name: {**live, "Image": IMAGE_IDS[role]} for role, (name, _) in parity.TARGETS.items()}
        calls = []

        def fake(command, root, *, input_text=None):
            calls.append(command)
            if command[-3:] == ["config", "--format", "json"]:
                if input_text is None:
                    return model
                self.assertEqual(command[-5:-3], ["-f", "-"])
                overrides = json.loads(input_text)["services"]
                self.assertEqual(overrides, {
                    name: {"image": IMAGE_IDS[role], "pull_policy": "never"}
                    for role, (_, name) in parity.TARGETS.items()
                })
                return {**model, "services": {name: {**service, **overrides[name]}
                                             for name, service in model["services"].items()}}
            if command[:3] == ["docker", "container", "inspect"]:
                return [lives[command[-1]]]
            if command[:3] == ["docker", "image", "inspect"]:
                ref = command[-1]
                return [{**image, "Id": ref}] if ref in IMAGE_IDS.values() else []
            self.fail("unexpected subprocess")

        with tempfile.TemporaryDirectory() as temp:
            for name in parity.COMPOSE_FILES:
                Path(temp, name).touch()
            output = StringIO()
            with mock.patch.object(parity, "inspect_json", side_effect=fake), redirect_stdout(output):
                self.assertEqual(parity.main(["--root", temp, "--check-live-image-pins"]), 2)
            self.assertEqual({path.name for path in Path(temp).iterdir()}, set(parity.COMPOSE_FILES))
        report = output.getvalue()
        self.assertIn("backend.image_tag_matches: NEEDS ACTION", report)
        self.assertIn("backend.pin_candidate_image_matches: PASS", report)
        self.assertIn("worker.pin_candidate_image_matches: PASS", report)
        self.assertIn("pin_candidate_other_runtime_checks_match: PASS", report)
        self.assertIn("pin_candidate_scope_matches: PASS", report)
        self.assertIn("deployment_authorized: false", report)
        for secret in (*IMAGE_IDS.values(), "do-not-echo", "/sensitive/"):
            self.assertNotIn(secret, report)
        self.assertEqual(sum(command[-3:] == ["config", "--format", "json"] for command in calls), 2)

    def test_image_pin_candidate_fails_closed_on_bad_id_or_unrelated_parity_difference(self):
        live, _, _, model = fixture()
        with mock.patch.object(parity, "inspect_json") as docker:
            for ready in (True, False):
                with self.subTest(ready=ready):
                    checks = parity.image_pin_checks(model, {"backend": live, "worker": live},
                                                     ["docker", "compose"], Path("/nas"), ready)
                    self.assertFalse(checks["pin_candidate_scope_matches"])
                    self.assertFalse(checks["backend.pin_candidate_image_matches"])
            docker.assert_not_called()

    def test_image_pin_candidate_fails_closed_on_unexpected_compose_delta(self):
        live, _, _, model = fixture()
        lives = {role: {**live, "Image": ref} for role, ref in IMAGE_IDS.items()}
        candidate = {**model, "services": {
            service: {**model["services"][service], "image": IMAGE_IDS[role], "pull_policy": "never"}
            for role, (_, service) in parity.TARGETS.items()
        }}
        candidate["services"]["backend"]["environment"] = {"RFRIENDS_ENABLE_WRITES": "1"}
        with mock.patch.object(parity, "inspect_json", return_value=candidate) as docker:
            checks = parity.image_pin_checks(model, lives, ["docker", "compose"], Path("/nas"), True)
        self.assertFalse(checks["pin_candidate_scope_matches"])
        self.assertFalse(checks["worker.pin_candidate_image_matches"])
        docker.assert_called_once()

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI unavailable locally")
    def test_image_pin_candidate_renders_real_compose_without_changing_other_settings(self):
        lives = {role: {"Image": ref} for role, ref in IMAGE_IDS.items()}
        with tempfile.TemporaryDirectory(prefix="radioflix-pin-fixture-") as temp:
            root = Path(temp)
            (root / "compose.json").write_text(json.dumps({"services": {
                "backend": {"image": "example/backend:test", "build": ".", "ports": ["8001:8000"],
                            "environment": {"RFRIENDS_ENABLE_WRITES": "0"}, "volumes": ["./recordings:/recordings:ro"]},
                "timefree-worker": {"image": "example/worker:test", "network_mode": "none"},
                "frontend": {"image": "example/frontend:test"},
            }}), encoding="utf-8")
            compose = ["docker", "compose", "-p", "radioflix-pin-fixture", "-f", "compose.json"]
            original = parity.inspect_json
            model = original([*compose, "config", "--format", "json"], root)
            self.assertIsInstance(model, dict)

            def unprivileged(command, root, *, input_text=None):
                if command[:3] == ["docker", "image", "inspect"]:
                    return [{"Id": command[-1]}] if command[-1] in IMAGE_IDS.values() else []
                self.assertEqual(command, [*compose, "-f", "-", "config", "--format", "json"])
                return original(command, root, input_text=input_text)

            with mock.patch.object(parity, "inspect_json", side_effect=unprivileged):
                checks = parity.image_pin_checks(model, lives, compose, root, True)
        self.assertEqual(set(checks.values()), {True})

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI unavailable locally")
    def test_compose_config_preserves_empty_and_null_launch_overrides(self):
        # Render synthetic inputs only: no daemon inspection, pull, or start.
        with tempfile.TemporaryDirectory(prefix="radioflix-launch-fixture-") as temp:
            config = Path(temp) / "compose.json"
            cases = {
                "inherit": (dict(command=None, entrypoint=None), ["run"], ["image-wrapper"], (True, True)),
                "empty_entrypoint": (dict(command=["run"], entrypoint=[]), ["run"], None, (True, True)),
                "empty_command": (dict(command=[], entrypoint=None), None, ["image-wrapper"], (True, True)),
                "clear_both": (dict(command=[], entrypoint=[]), None, None, (False, False)),
                "replace_entrypoint": (dict(entrypoint=["wrapper"]), None, ["wrapper"], (True, True)),
            }
            config.write_text(json.dumps({"services": {
                name.replace("_", "-"): {"image": "example/fixture:test", **overrides}
                for name, (overrides, _, _, _) in cases.items()
            }}), encoding="utf-8")
            rendered = subprocess.run(
                ["docker", "compose", "-p", "radioflix-launch-fixture", "-f", str(config), "config", "--format", "json"],
                cwd=temp, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            services = json.loads(rendered.stdout)["services"]
        image = {"Config": {"Cmd": ["run"], "Entrypoint": ["image-wrapper"]}}
        for name, (_, command, entrypoint, expected) in cases.items():
            with self.subTest(name=name):
                live = {"Config": {"Cmd": command, "Entrypoint": entrypoint}}
                self.assertEqual(parity.launch_matches(live, image, services[name.replace("_", "-")]), expected)

    def test_launch_distinguishes_command_and_entrypoint_mismatches(self):
        live, image, service, _ = fixture()
        live["Config"]["Cmd"] = ["run", "--different"]
        self.assertEqual(parity.launch_matches(live, image, service), (False, True))
        service["command"] = ["run", "--different"]
        live["Config"]["Entrypoint"] = ["wrapper"]
        self.assertEqual(parity.launch_matches(live, image, service), (True, False))

    def test_null_overrides_inherit_the_image_defaults(self):
        live, image, service, _ = fixture()
        live["Config"]["Entrypoint"] = image["Config"]["Entrypoint"] = ["wrapper"]
        service.update(command=None, entrypoint=None)
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))

    def test_image_inspect_may_omit_empty_entrypoint(self):
        live, image, service, _ = fixture()
        image["Config"].pop("Entrypoint")
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))
        live["Config"]["Cmd"].append("extra")
        self.assertEqual(parity.launch_matches(live, image, service), (False, True))

    def test_image_inspect_may_omit_empty_command_or_both_defaults(self):
        live, image, service, _ = fixture()
        live["Config"].update(Cmd=None, Entrypoint=["wrapper"])
        image["Config"].update(Entrypoint=["wrapper"])
        image["Config"].pop("Cmd")
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))
        image["Config"].pop("Entrypoint")
        self.assertEqual(parity.launch_matches(live, image, service), (False, False))
        service["entrypoint"] = ["wrapper"]
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))

    def test_missing_image_config_or_malformed_fields_are_not_empty_defaults(self):
        live, image, service, _ = fixture()
        self.assertEqual(parity.launch_matches(live, {}, service), (False, False))
        image["Config"]["Entrypoint"] = "not-an-argv"
        self.assertEqual(parity.launch_matches(live, image, service), (False, False))

    def test_overridden_entrypoint_does_not_inherit_image_command(self):
        live, image, service, _ = fixture()
        service["entrypoint"] = ["wrapper"]
        live["Config"].update(Cmd=None, Entrypoint=["wrapper"])
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))
        service["command"] = ["explicit"]
        self.assertEqual(parity.launch_matches(live, image, service), (False, True))
        live["Config"]["Cmd"] = ["explicit"]
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))

    def test_explicit_empty_values_are_not_implicit_inheritance(self):
        live, image, service, _ = fixture()
        image["Config"]["Entrypoint"] = ["image-wrapper"]
        service.update(command=["run"], entrypoint=[])
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))
        service["command"] = []
        self.assertEqual(parity.launch_matches(live, image, service), (False, False))
        service["entrypoint"] = None
        live["Config"].update(Cmd=None, Entrypoint=["image-wrapper"])
        self.assertEqual(parity.launch_matches(live, image, service), (True, True))

    def test_missing_malformed_launch_config_fails_closed(self):
        live, image, service, _ = fixture()
        self.assertEqual(parity.launch_matches(live, None, service), (False, False))
        service["command"] = [3]
        self.assertEqual(parity.launch_matches(live, image, service), (False, False))
        service.pop("command")
        live["Config"].pop("Entrypoint")
        self.assertEqual(parity.launch_matches(live, image, service), (False, False))

    def test_missing_live_image_id_never_matches(self):
        live, _, service, _ = fixture()
        live.pop("Image")
        with mock.patch.object(parity, "inspect_json") as docker:
            self.assertFalse(parity.image_matches(live, service, Path("/nas")))
            docker.assert_not_called()

    def test_identical_inputs_pass_bounded_checks(self):
        live, image, service, model = fixture()
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertEqual(set(checks.values()), {True})

    def test_environment_difference_does_not_print_secret(self):
        live, image, service, model = fixture()
        service["environment"]["TOKEN"] = "different"
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertFalse(checks["declared_environment_matches"])
        self.assertFalse(checks["no_extra_environment"])
        self.assertNotIn("do-not-echo", str(checks))

    def test_unexpected_environment_from_disappeared_overlay_detected(self):
        live, image, service, model = fixture()
        live["Config"]["Env"].append("VANISHED_OVERRIDE=secret")
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertTrue(checks["declared_environment_matches"])
        self.assertFalse(checks["no_extra_environment"])

    def test_mount_source_and_permission_changes_are_detected(self):
        live, image, service, model = fixture()
        service["volumes"][0]["source"] = "/sensitive/wrong"
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertFalse(checks["mount_sources_and_modes_match"])
        service["volumes"][0]["source"] = "/sensitive/recordings"
        service["volumes"][0]["read_only"] = False
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertFalse(checks["mount_sources_and_modes_match"])

    def test_worker_sandbox_change_is_detected(self):
        live, image, service, model = fixture()
        live["HostConfig"]["ReadonlyRootfs"] = True
        service["read_only"] = True
        service["cap_drop"] = ["ALL"]
        with mock.patch.object(parity, "inspect_json", return_value=[{"Id": "sha256:live"}]):
            checks = parity.evaluate(live, image, service, model, Path("/nas"))
        self.assertFalse(checks["security_settings_match"])

    def test_unknown_or_duplicate_env_fails_closed(self):
        live, image, service, model = fixture()
        live["Config"]["Env"].append("TOKEN=another")
        self.assertEqual(parity.env_matches(live, image, service), (False, False))
        self.assertIsNone(parity.unique_env(["BROKEN", "SAFE=1"]))

    def test_network_mismatch_is_detected(self):
        live, image, service, model = fixture()
        live["NetworkSettings"]["Networks"]["unexpected"] = {}
        self.assertFalse(parity.network_matches(live, service, model))

    def test_main_only_runs_inspect_and_compose_config_no_mutations_or_secret_output(self):
        live, image, service, model = fixture()
        image["Config"].pop("Entrypoint")  # Docker Engine API v1.52+ image inspect
        service["command"] = live["Config"]["Cmd"] = ["run", "sensitive-argument"]
        commands = []

        def fake(command, root):
            commands.append(command)
            if command[-3:] == ["config", "--format", "json"]:
                return model
            if command[:3] == ["docker", "container", "inspect"]:
                return [live]
            if command[:3] == ["docker", "image", "inspect"]:
                if command[-1] == "radioflix-backend":
                    return [{"Id": "sha256:live"}]
                return [image]
            self.fail("unexpected subprocess")

        with tempfile.TemporaryDirectory() as tmp:
            for name in parity.COMPOSE_FILES:
                Path(tmp, name).touch()
            output = StringIO()
            with mock.patch.object(parity, "inspect_json", side_effect=fake):
                with redirect_stdout(output):
                    self.assertEqual(parity.main(["--root", tmp]), 0)
        self.assertIn("read_only: true", output.getvalue())
        self.assertIn("deployment_authorized: false", output.getvalue())
        self.assertNotIn("TOKEN", output.getvalue())
        self.assertNotIn("/sensitive/", output.getvalue())
        self.assertNotIn("sensitive-argument", output.getvalue())
        self.assertIn("backend.command_matches: PASS", output.getvalue())
        self.assertIn("backend.command_vs_running_image: DIFFERENT", output.getvalue())
        self.assertIn("backend.entrypoint_vs_running_image: SAME", output.getvalue())
        self.assertEqual(sum(command[:3] == ["docker", "container", "inspect"] for command in commands), 2)
        self.assertTrue(all(command[:2] in (["docker", "container"], ["docker", "image"], ["docker", "compose"])
                            for command in commands))

    def test_main_marks_launch_unknown_if_running_image_cannot_be_inspected(self):
        live, _, _, model = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            for name in parity.COMPOSE_FILES:
                Path(tmp, name).touch()
            output = StringIO()
            # Compose, then container, running image and candidate image for each role.
            with mock.patch.object(parity, "inspect_json", side_effect=[model, [live], None, None, [live], None, None]):
                with redirect_stdout(output):
                    self.assertEqual(parity.main(["--root", tmp]), 2)
        self.assertIn("backend.command_matches: NEEDS ACTION", output.getvalue())
        self.assertIn("worker.entrypoint_vs_running_image: UNKNOWN", output.getvalue())

    def test_missing_compose_inputs_do_not_probe_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(parity, "inspect_json") as docker:
                with redirect_stdout(StringIO()):
                    self.assertEqual(parity.main(["--root", tmp]), 2)
            docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
