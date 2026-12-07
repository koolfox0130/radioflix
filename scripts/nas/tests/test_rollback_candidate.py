"""Fail-closed tests for the read-only NAS rollback candidate."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import stat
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

        def fake(command, root, *, input_text=None, env=None):
            calls.append(command)
            if command[:2] == ["docker", "compose"]:
                self.assertEqual(command[-3:], ["config", "--format", "json"])
                if Path(command[-4]).name == parity.COMPOSE_FILES[-1]:
                    return model
                self.assertEqual(command[-5], "-f")
                overrides = json.loads(input_text if command[-4] == "-" else Path(command[-4]).read_text())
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
            private = Path(work) / "separate-private"
            private.mkdir(mode=0o700)
            # The destination must be outside the checkout.
            with tempfile.TemporaryDirectory() as elsewhere:
                output_path = Path(elsewhere) / "rollback.json"
                argv = ["--root", work, "--save-rollback-overlay", str(output_path)]
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(parity.main(argv), 0)
                self.assertIn("rollback_overlay.saved_and_compose_verified: PASS", output.getvalue())
                self.assertIn("read_only: false", output.getvalue())
                self.assertNotIn(elsewhere, output.getvalue())
                self.assertNotIn("do-not-echo", output_path.read_text())
                self.assertEqual(stat.S_IMODE(output_path.stat().st_mode), 0o600)
                self.assertEqual(set(json.loads(output_path.read_text())), {"services", "networks"})
                before = output_path.read_bytes()
                verify_args = ["--root", work, "--verify-saved-rollback-overlay", str(output_path)]
                verification = StringIO()
                with redirect_stdout(verification):
                    self.assertEqual(parity.main(verify_args), 0)
                self.assertIn("rollback_overlay.saved_matches_current_candidate: PASS", verification.getvalue())
                self.assertIn("read_only: true", verification.getvalue())
                self.assertIn("deployment_authorized: false", verification.getvalue())
                self.assertEqual(output_path.read_bytes(), before)
                for name in (*parity.COMPOSE_FILES, parity.ROLLBACK_ENV):
                    path = Path(elsewhere) / name
                    path.touch(mode=0o600)
                bundle_args = ["--root", work, "--verify-saved-rollback-inputs", elsewhere]
                verification = StringIO()
                with redirect_stdout(verification):
                    self.assertEqual(parity.main(bundle_args), 0)
                bundle_log = verification.getvalue()
                self.assertIn("rollback_inputs.saved_match_current_candidate: PASS", bundle_log)
                self.assertIn("read_only: true", bundle_log)
                self.assertIn("deployment_performed: false", bundle_log)
                self.assertNotIn(elsewhere, bundle_log)
                self.assertNotIn("do-not-echo", bundle_log)
                (Path(elsewhere) / parity.COMPOSE_FILES[0]).unlink()
                with redirect_stdout(StringIO()):
                    self.assertEqual(parity.main(bundle_args), 2)
                output_path.chmod(0o644)
                with redirect_stdout(StringIO()):
                    self.assertEqual(parity.main(verify_args), 2)
                output_path.chmod(0o600)
                output_path.write_bytes(before + b" ")
                with redirect_stdout(StringIO()):
                    self.assertEqual(parity.main(verify_args), 2)
                self.assertEqual(output_path.read_bytes(), before + b" ")
                output_path.write_bytes(before)
                with redirect_stdout(StringIO()):
                    self.assertEqual(parity.main(argv), 2)
                self.assertEqual(output_path.read_bytes(), before)
            with redirect_stdout(StringIO()):
                self.assertEqual(parity.main(["--root", work, "--save-rollback-overlay",
                                              str(private / "rollback.json")]), 2)
            self.assertEqual(list(private.iterdir()), [])
            model["services"]["rfriends-gateway"]["environment"]["RFRIENDS_ENABLE_WRITES"] = "1"
            with tempfile.TemporaryDirectory() as elsewhere, redirect_stdout(StringIO()):
                output_path = Path(elsewhere) / "rollback.json"
                self.assertEqual(parity.main(["--root", work, "--save-rollback-overlay",
                                              str(output_path)]), 2)
                self.assertFalse(output_path.exists())
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(parity.main(["--root", work, "--check-rollback-candidate"]), 2)
            self.assertIn("rollback_candidate.write_gates_remain_off: NEEDS ACTION", output.getvalue())

    def test_no_publication_if_staged_compose_differs_or_directory_is_not_private(self):
        model, lives, *_ = models()
        overlay, (candidate, _) = parity.rollback_plan(model, lives)
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as checkout:
            folder = Path(work)
            dest = folder / "rollback.json"
            with mock.patch.object(parity, "inspect_json", return_value={"unexpected": True}) as probe:
                self.assertFalse(parity.save_rollback_overlay(dest, overlay, candidate, ["docker", "compose"], Path(checkout)))
                probe.assert_called_once()
                self.assertEqual(list(folder.iterdir()), [])
                folder.chmod(0o755)
                probe.reset_mock()
                self.assertFalse(parity.save_rollback_overlay(dest, overlay, candidate, ["docker", "compose"], Path(checkout)))
                probe.assert_not_called()
                self.assertEqual(list(folder.iterdir()), [])

    def test_verify_saved_overlay_rejects_symlink_render_drift_and_file_replacement(self):
        model, lives, *_ = models()
        overlay, (candidate, _) = parity.rollback_plan(model, lives)
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as checkout:
            path = Path(work) / "rollback.json"
            path.write_text(json.dumps(overlay, sort_keys=True) + "\n")
            path.chmod(0o600)
            link = path.with_name("linked.json")
            link.symlink_to(path)
            with mock.patch.object(parity, "inspect_json", return_value={"changed": True}) as render:
                self.assertFalse(parity.verify_saved_rollback_overlay(
                    link, overlay, candidate, ["docker", "compose"], Path(checkout)))
                render.assert_not_called()
                self.assertFalse(parity.verify_saved_rollback_overlay(
                    path, overlay, candidate, ["docker", "compose"], Path(checkout)))
                render.assert_called_once()

            def replace_file(*args, **kwargs):
                new = path.with_name("replacement.json")
                new.write_bytes(path.read_bytes())
                new.chmod(0o600)
                new.replace(path)
                return candidate

            with mock.patch.object(parity, "inspect_json", side_effect=replace_file):
                self.assertFalse(parity.verify_saved_rollback_overlay(
                    path, overlay, candidate, ["docker", "compose"], Path(checkout)))

    def test_saved_bundle_verification_rejects_unsafe_or_changed_inputs(self):
        baseline, lives, *_ = models()
        overlay, (candidate, _) = parity.rollback_plan(baseline, lives)
        with tempfile.TemporaryDirectory() as work:
            root, bundle = (Path(work) / name for name in ("checkout", "private"))
            root.mkdir()
            bundle.mkdir(mode=0o700)
            source_name = parity.COMPOSE_FILES[-1]
            source_bytes = "services: {}\n"
            for name in parity.COMPOSE_FILES:
                (root / name).write_text(source_bytes)
                (bundle / name).write_text(source_bytes)
            env_path = bundle / parity.ROLLBACK_ENV
            env_path.write_text("RFRIENDS_AREA=JP28\n")
            overlay_path = bundle / parity.ROLLBACK_OVERLAY
            overlay_path.write_text(json.dumps(overlay, sort_keys=True) + "\n")
            for path in bundle.iterdir():
                path.chmod(0o600)

            def verify():
                return parity.verify_saved_rollback_inputs(
                    bundle, overlay, candidate, baseline, ["docker", "compose"], root)

            with mock.patch.object(parity, "inspect_json", side_effect=[candidate, baseline]) as render:
                self.assertTrue(verify())
                self.assertEqual(render.call_count, 2)
                args, kwargs = render.call_args_list[0]
                self.assertEqual(set(kwargs["env"]) - {"PATH", "HOME"}, set())
                self.assertEqual(args[0][-3:], ["config", "--format", "json"])
                self.assertEqual(args[0][args[0].index("--env-file") + 1], str(env_path))
                self.assertEqual([args[0][j+1] for j, x in enumerate(args[0]) if x == "-f"],
                                 [str(bundle / n) for n in (*parity.COMPOSE_FILES, parity.ROLLBACK_OVERLAY)])
            with mock.patch.object(parity, "inspect_json", side_effect=[candidate, {}]):
                self.assertFalse(verify())
            with mock.patch.object(parity, "inspect_json") as render:
                for content in ("RFRIENDS_ENABLE_WRITES=1\n", "COMPOSE_FILE=other.yml\n",
                                "RFRIENDS_AREA=JP28\nRFRIENDS_AREA=JP13\n", "SECRET=not-real\n"):
                    env_path.write_text(content)
                    self.assertFalse(verify())
                env_path.write_text("RFRIENDS_AREA=JP28\n")
                env_path.chmod(0o644)
                self.assertFalse(verify())
                env_path.chmod(0o600)
                source = bundle / source_name
                source.write_text(source_bytes + "# not identical\n")
                self.assertFalse(verify())
                source.unlink()
                source.symlink_to(root / source_name)
                self.assertFalse(verify())
                source.unlink()
                source.write_text(source_bytes)
                source.chmod(0o600)
                render.assert_not_called()

            def replace(command, *args, **kwargs):
                if "--env-file" in command:
                    tmp = env_path.with_suffix(".new")
                    tmp.write_bytes(env_path.read_bytes())
                    tmp.chmod(0o600)
                    tmp.replace(env_path)
                    return candidate
                return baseline

            with mock.patch.object(parity, "inspect_json", side_effect=replace):
                self.assertFalse(verify())

    def test_save_bundle_only_copies_reviewed_yaml_and_selected_values(self):
        baseline, lives, *_ = models()
        baseline["services"]["backend"]["environment"]["RFRIENDS_AREA"] = "JP28"
        baseline["services"]["backend"]["build"] = {"args": {"RADIOFLIX_GIT_SHA": "abcdeff",
                                                            "OTHER": "fixture-secret"}}
        overlay, (candidate, _) = parity.rollback_plan(baseline, lives)
        with tempfile.TemporaryDirectory() as work:
            area = Path(work)
            root, parent = area / "checkout", area / "private"
            root.mkdir()
            parent.mkdir(mode=0o700)
            (root / ".env").write_text("PRIVATE=fixture-secret\n")
            secrets = root / "secrets"
            secrets.mkdir()
            (secrets / "rfriends_token").write_text("fixture-secret\n")
            for name in parity.COMPOSE_FILES:
                shutil.copyfile(SCRIPT_ROOT / name, root / name)
            destination = parent / "bundle"
            with mock.patch.object(parity, "inspect_json") as render, redirect_stdout(StringIO()) as output:
                self.assertEqual(parity.main(["--root", str(root), "--check-rollback-reviewed-bases"]), 0)
                self.assertIn("rollback_inputs.reviewed_bases_match: PASS", output.getvalue())
                self.assertIn("read_only: true", output.getvalue())
                render.assert_not_called()
                self.assertFalse(destination.exists())

            def save(path=destination):
                return parity.save_rollback_inputs(
                    path, overlay, candidate, baseline, ["docker", "compose"], root)

            with mock.patch.object(parity, "inspect_json", side_effect=[candidate, baseline]):
                self.assertTrue(save())
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
            self.assertEqual(set(x.name for x in destination.iterdir()),
                             {*parity.COMPOSE_FILES, parity.ROLLBACK_ENV, parity.ROLLBACK_OVERLAY})
            previous = {}
            for x in destination.iterdir():
                self.assertEqual(stat.S_IMODE(x.stat().st_mode), 0o600)
                previous[x.name] = x.read_bytes()
                self.assertNotIn(b"fixture-secret", previous[x.name])
            self.assertEqual(previous[parity.ROLLBACK_ENV],
                             b"RFRIENDS_AREA=JP28\nRADIOFLIX_GIT_SHA=abcdeff\nRFRIENDS_ENABLE_WRITES=0\n")
            with mock.patch.object(parity, "inspect_json") as render:
                self.assertFalse(save())  # no overwrite, no re-render
                self.assertEqual({x.name: x.read_bytes() for x in destination.iterdir()}, previous)
                bad = parent / "new"
                candidate["services"]["backend"]["environment"]["RFRIENDS_AREA"] = "JP28\nNEW=bad"
                self.assertFalse(save(bad))
                candidate["services"]["backend"]["environment"]["RFRIENDS_AREA"] = "JP28"
                parent.chmod(0o755)
                self.assertFalse(save(bad))
                parent.chmod(0o700)
                render.assert_not_called()
                self.assertFalse(bad.exists())
            with mock.patch.object(parity, "inspect_json", return_value={"drift": True}):
                self.assertFalse(save(bad))
                self.assertFalse(bad.exists())
            # Unknown YAML may contain credentials. Refuse it before any
            # output is written, including if Compose would have ignored it.
            with (root / parity.COMPOSE_FILES[0]).open("a") as f:
                f.write("# fixture-secret\n")
            with mock.patch.object(parity, "inspect_json") as render:
                self.assertFalse(save(bad))
                render.assert_not_called()
                self.assertFalse(bad.exists())
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(parity.main(
                        ["--root", str(root), "--save-rollback-inputs", str(bad)]), 2)
                self.assertIn("rollback_inputs.reviewed_bases_match: NEEDS ACTION", output.getvalue())
                self.assertNotIn("fixture-secret", output.getvalue())
                render.assert_not_called()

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
        with tempfile.TemporaryDirectory() as work:
            dest = Path(work) / "rollback.json"
            overlay, _ = parity.rollback_plan(baseline, lives)
            self.assertTrue(parity.save_rollback_overlay(dest, overlay, candidate, command, root))
            self.assertEqual(parity.inspect_json([*command, "-f", str(dest), "config", "--format", "json"], root),
                             candidate)
            self.assertTrue(parity.verify_saved_rollback_overlay(dest, overlay, candidate, command, root))


    def test_real_compose_replays_saved_inputs_after_fixture_sources_are_lost(self):
        if shutil.which("docker") is None:
            self.skipTest("Docker CLI unavailable")
        _, lives, *_ = models()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / "checkout"
            saved = Path(work) / "private"
            root.mkdir()
            saved.mkdir(mode=0o700)
            for name in parity.COMPOSE_FILES:
                shutil.copyfile(SCRIPT_ROOT / name, root / name)
            # Synthetic input only: never read the host's dotenv or live secrets.
            env_name = "rollback-fixture.env"
            (root / env_name).write_text("RFRIENDS_AREA=JP28\nRFRIENDS_ENABLE_WRITES=1\n")

            def command(folder, names=parity.COMPOSE_FILES):
                cmd = ["docker", "compose", "--project-directory", str(root),
                       "-p", "radioflix-rollback-replay", "--env-file", str(folder / env_name)]
                for name in names:
                    cmd.extend(("-f", str(folder / name)))
                return cmd

            def render(cmd):
                return parity.inspect_json([*cmd, "config", "--format", "json"], root)

            # Shell variables override dotenv values in Compose. Use a known
            # environment, retaining only CLI discovery settings.
            cli_env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
            with mock.patch.dict(os.environ, cli_env, clear=True):
                base = render(command(root))
                self.assertIsNotNone(base)
                self.assertEqual(base["services"]["backend"]["environment"]["RFRIENDS_AREA"], "JP28")
                self.assertEqual(base["services"]["backend"]["environment"]["RFRIENDS_ENABLE_WRITES"], "0")
                candidate = parity.rollback_model(base, lives, command(root), root)
                self.assertIsNotNone(candidate)
                overlay, _ = parity.rollback_plan(base, lives)
                approved_parent = Path(work) / "save-parent"
                approved_parent.mkdir(mode=0o700)
                auto = approved_parent / "bundle"
                self.assertTrue(parity.save_rollback_inputs(auto, overlay, candidate, base, command(root), root))
                self.assertTrue(parity.verify_saved_rollback_inputs(auto, overlay, candidate, base, command(root), root))
                output = saved / "rollback.json"
                self.assertTrue(parity.save_rollback_overlay(output, overlay, candidate, command(root), root))

                for name in (*parity.COMPOSE_FILES, env_name):
                    shutil.copyfile(root / name, saved / name)
                    (saved / name).chmod(0o600)
                saved_env = saved / parity.ROLLBACK_ENV
                (saved / env_name).rename(saved_env)
                saved_env.write_text("RFRIENDS_AREA=JP28\nRFRIENDS_ENABLE_WRITES=0\n")
                self.assertTrue(parity.verify_saved_rollback_inputs(
                    saved, overlay, candidate, base, command(root), root))
                # Rendering all files may still succeed with wrong environment;
                # equality with the original model is the acceptance check.
                saved_env.write_text("RFRIENDS_AREA=JP13\nRFRIENDS_ENABLE_WRITES=0\n")
                self.assertFalse(parity.verify_saved_rollback_inputs(
                    saved, overlay, candidate, base, command(root), root))
                saved_env.rename(saved / env_name)
                (saved / env_name).write_text((root / env_name).read_text())
                for name in (*parity.COMPOSE_FILES, env_name):
                    (root / name).unlink()  # Only disposable fixture files.
                self.assertIsNone(render(command(root)))
                replay = command(saved) + ["-f", str(output)]
                self.assertEqual(render(replay), candidate)

                # Same files in a different order reopen a write gate in
                # this fixture. Do not mistake rendered output for a match.
                reordered = command(saved, (parity.COMPOSE_FILES[0], *reversed(parity.COMPOSE_FILES[1:])))
                wrong_order = render(reordered + ["-f", str(output)])
                self.assertIsNotNone(wrong_order)
                self.assertEqual(wrong_order["services"]["backend"]["environment"]["RFRIENDS_ENABLE_WRITES"], "1")
                self.assertNotEqual(wrong_order, candidate)
                (saved / env_name).write_text("RFRIENDS_AREA=JP13\nRFRIENDS_ENABLE_WRITES=1\n")
                wrong_env = render(replay)
                self.assertIsNotNone(wrong_env)
                self.assertEqual(wrong_env["services"]["backend"]["environment"]["RFRIENDS_AREA"], "JP13")
                self.assertNotEqual(wrong_env, candidate)


if __name__ == "__main__":
    unittest.main()
